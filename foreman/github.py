"""GitHub: reads through the owner's gh login (GET only), writes as openclaw-ops-assist[bot] with short-lived tokens."""

import base64
import json
import re
import ssl
import subprocess
import time
import urllib.error
import urllib.request

from . import policy

API = "https://api.github.com"
BOT = "openclaw-ops-assist[bot]"
MARKER_BRANCH, MARKER_FILE = "foreman/owner-marker", "owner.json"
APP_ID = 5509685
KEY_SERVICE = "openclaw-ops-assist/private-key"
QUERY = """query($login:String!){rateLimit{remaining resetAt} user(login:$login){repositories(first:70,isFork:false,
isArchived:false,ownerAffiliations:OWNER,orderBy:{field:PUSHED_AT,direction:DESC}){nodes{databaseId nameWithOwner name isPrivate
defaultBranchRef{name target{oid ... on Commit{statusCheckRollup{state}}}}
issues(first:40,states:OPEN,orderBy:{field:CREATED_AT,direction:ASC}){totalCount nodes{number title body createdAt
author{login __typename} labels(first:15){nodes{name}}}}
pullRequests(first:30,states:OPEN){totalCount nodes{number title headRefName headRefOid isDraft createdAt updatedAt body
author{login __typename} labels(first:10){nodes{name}} commits(last:1){nodes{commit{statusCheckRollup{state}}}}}}}}}}"""


# Colours and other terminal codes in a log.
ESCAPES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


class GitHubError(Exception):
    def __init__(self, message, status=0, retry_at=None):
        super().__init__(message)
        self.status = status
        self.retry_at = retry_at


def run(cmd, timeout):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise GitHubError(f"GitHub did not answer in {timeout} s") from None


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class GitHub:
    def __init__(self, cfg):
        self.cfg = cfg
        self.tokens = {}
        self.install = None

    # ---------- reads ----------

    def read(self, path, *flags):
        r = run([self.cfg["bin"]["gh"], "api", "-X", "GET", path, *flags], 60)
        if r.returncode:
            raise GitHubError(
                r.stderr.strip()[:300] or "gh failed",
                404 if "404" in r.stderr else 0,
                rate_pause(r.stderr),
            )
        return json.loads(r.stdout or "null")

    def snapshot(self):
        r = run(
            [
                self.cfg["bin"]["gh"],
                "api",
                "graphql",
                "-f",
                "query=" + QUERY,
                "-f",
                "login=" + self.cfg["owner"],
            ],
            90,
        )
        if r.returncode:
            raise GitHubError(
                r.stderr.strip()[:300] or "gh failed", 0, rate_pause(r.stderr)
            )
        data = json.loads(r.stdout)["data"]
        out = []
        for n in data["user"]["repositories"]["nodes"]:
            if n["name"] in self.cfg["skip_repos"] or not n["defaultBranchRef"]:
                continue
            ref = n["defaultBranchRef"]
            prs = []
            for p in n["pullRequests"]["nodes"]:
                c = p["commits"]["nodes"]
                prs.append(
                    {
                        "number": p["number"],
                        "title": p["title"],
                        "branch": p["headRefName"],
                        "sha": p["headRefOid"],
                        "draft": p["isDraft"],
                        "body": p["body"] or "",
                        "author": login(p["author"]),
                        "created": p["createdAt"],
                        "updated": p["updatedAt"],
                        "labels": [x["name"] for x in p["labels"]["nodes"]],
                        "ci": rollup(
                            c[0]["commit"]["statusCheckRollup"] if c else None
                        ),
                    }
                )
            issues = [
                {
                    "number": i["number"],
                    "title": i["title"],
                    "body": i["body"] or "",
                    "created": i["createdAt"],
                    "author": login(i["author"]),
                    "labels": [x["name"] for x in i["labels"]["nodes"]],
                }
                for i in n["issues"]["nodes"]
            ]
            if n["issues"]["totalCount"] > len(issues):
                issues = self.open_issues(n["nameWithOwner"])
            out.append(
                {
                    "id": n.get("databaseId"),
                    "full_name": n["nameWithOwner"],
                    "private": n["isPrivate"],
                    "default_branch": ref["name"],
                    "main_sha": ref["target"]["oid"],
                    "main_ci": rollup(ref["target"].get("statusCheckRollup")),
                    "issue_count": n["issues"]["totalCount"],
                    "pr_count": n["pullRequests"]["totalCount"],
                    "issues": issues,
                    "prs": prs,
                }
            )
        return {"repos": out, "remaining": data["rateLimit"]["remaining"]}

    def pr(self, repo, number):
        return self.read(f"repos/{repo}/pulls/{number}")

    def default_branch(self, repo):
        return self.read(f"repos/{repo}")["default_branch"]

    def find_pr(self, repo, branch):
        owner = repo.split("/")[0]
        found = self.read(
            f"repos/{repo}/pulls?state=all&head={owner}:{branch}&per_page=5"
        )
        return found[0] if found else None

    def listed(self, path, key):
        """Every row of a list that GitHub returns in pages under one key."""
        out = []
        join = "&" if "?" in path else "?"
        for page in range(1, 31):
            rows = self.read(f"{path}{join}per_page=100&page={page}")[key]
            out += rows
            if len(rows) < 100:
                return out
        raise GitHubError(f"too many {key} to check", 422)

    def never_started(self, repo, check):
        """Whether GitHub calls a job failed that it refused to start, as it does while a bill is unpaid. A note on
        the check says so, but a step can print the same words, so the job must have run no step either."""
        if check["conclusion"] != "failure" or not (check.get("output") or {}).get(
            "annotations_count"
        ):
            return False
        notes = self.read(f"repos/{repo}/check-runs/{check['id']}/annotations")
        told = any(
            (n.get("message") or "").startswith("The job was not started because")
            for n in notes
        )
        # A check that Actions made has the id of its job.
        return (
            told and not self.read(f"repos/{repo}/actions/jobs/{check['id']}")["steps"]
        )

    def ci(self, repo, sha):
        """("none"|"pending"|"success"|"skipped"|"failure"|"cancelled", names of the failed or cancelled checks) for a
        commit. "skipped" means checks exist and none of them ran."""
        runs = self.listed(f"repos/{repo}/commits/{sha}/check-runs", "check_runs")
        states = [
            (
                c["name"],
                "pending"
                if c["status"] != "completed"
                else "cancelled"
                if self.never_started(repo, c)
                else c["conclusion"],
                c.get("details_url"),
            )
            for c in runs
        ]
        states += [
            (s["context"], s["state"], s.get("target_url"))
            for s in self.listed(f"repos/{repo}/commits/{sha}/status", "statuses")
        ]
        fine = ("success", "neutral", "skipped", "pending", None)
        cut_short = ("cancelled", "stale")
        # The workflow runs that already show a failed or cancelled job of their own, by that job's name.
        shown, going = {"failed": set(), "cut": set()}, set()
        for _, s, u in states:
            m = re.search(r"/actions/runs/(\d+)", u or "")
            if m and s in ("pending", None):
                going.add(m[1])
            if m and s not in fine:
                shown["cut" if s in cut_short else "failed"].add(m[1])
        # A workflow that is queued or held back has no check run yet, so the runs are read too.
        for w in self.listed(
            f"repos/{repo}/actions/runs?head_sha={sha}", "workflow_runs"
        ):
            # One held for approval says "completed" and has run nothing.
            if w["status"] != "completed" or w["conclusion"] == "action_required":
                states.append((w["name"], "pending", w.get("html_url")))
            elif w["conclusion"] in (
                "failure",
                "startup_failure",
                "timed_out",
                "cancelled",
                "stale",
            ):
                # Its own name would look like one more failing check, and names are compared between commits.
                told = shown["failed"]
                # When no runner took a job, GitHub cancels the job and calls the run a failure.
                if w["conclusion"] in cut_short + ("failure",):
                    told = told | shown["cut"]
                if str(w.get("id")) not in told:
                    # It ended between the two reads, so which of its jobs failed is known at the next one.
                    late = str(w.get("id")) in going
                    how = "pending" if late else w["conclusion"]
                    states.append((w["name"], how, w.get("html_url")))
        if not states:
            return "none", []
        bad = [(n, u) for n, s, u in states if s not in fine + cut_short]
        if bad:
            return "failure", bad
        if any(s in ("pending", None) for _, s, _ in states):
            return "pending", []
        # A run that was cut short says nothing about the code, and is no pass either.
        cut = [(n, u) for n, s, u in states if s in cut_short]
        if cut:
            return "cancelled", cut
        passed = any(s == "success" for _, s, _ in states)
        return ("success" if passed else "skipped"), []

    def passed(self, repo, sha):
        """The names of the checks and workflows that passed on a commit."""
        runs = self.listed(f"repos/{repo}/commits/{sha}/check-runs", "check_runs")
        said = self.listed(f"repos/{repo}/commits/{sha}/status", "statuses")
        # ci() names a workflow that failed before it had any job.
        flows = self.listed(
            f"repos/{repo}/actions/runs?head_sha={sha}", "workflow_runs"
        )
        names = {c["name"] for c in runs + flows if c["conclusion"] == "success"}
        return names | {s["context"] for s in said if s["state"] == "success"}

    def rerun(self, repo, urls):
        """Run again the Actions jobs that were cut short, given their check or run URLs. A run that is already going
        again is left alone, so asking twice is safe. Returns how many runs were asked for."""
        runs = {}
        for url in urls:
            m = re.search(r"/actions/runs/(\d+)(?:/job/(\d+))?", url or "")
            if m:
                # A run cancelled before it had any job is known by its own URL only.
                runs.setdefault(m[1], []).extend([m[2]] if m[2] else [])
        asked = 0
        for run_id, jobs in runs.items():
            if (
                self.read(f"repos/{repo}/actions/runs/{run_id}")["status"]
                != "completed"
            ):
                continue
            # One job is run alone; with several, the whole run is the one request that covers them all.
            what = f"jobs/{jobs[0]}" if len(jobs) == 1 else f"runs/{run_id}"
            tok = self.token(repo, actions="write")
            self._call("POST", f"/repos/{repo}/actions/{what}/rerun", tok)
            asked += 1
        return asked

    def parent(self, repo, sha):
        return self.read(f"repos/{repo}/commits/{sha}")["parents"][0]["sha"]

    def failed_log(self, repo, url):
        """The end of a failed Actions job's log, for the fixer."""
        try:
            job = url.rstrip("/").rsplit("/job/", 1)[1].split("?")[0]
            r = subprocess.run(
                [
                    self.cfg["bin"]["gh"],
                    "api",
                    "-X",
                    "GET",
                    f"repos/{repo}/actions/jobs/{int(job)}/logs",
                    # Without it gh fails on any log with colours in it.
                    "--allow-escape-sequences",
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if r.returncode:
                return ""
            log = ESCAPES.sub("", r.stdout)
            # It goes to a model. Looked for before the cut, since a pattern needs the start of the secret.
            if policy.leaked_secret(log[-12000:]):
                return "(left out: it held what looks like a secret)"
            return log[-6000:]
        except (IndexError, ValueError, subprocess.SubprocessError):
            return ""

    def pr_files(self, repo, number):
        """Every path a pull request touches, old names of renamed files included."""
        out = []
        for page in range(1, 31):
            rows = self.read(
                f"repos/{repo}/pulls/{number}/files?per_page=100&page={page}"
            )
            for f in rows:
                out += [f[k] for k in ("filename", "previous_filename") if f.get(k)]
            if len(rows) < 100:
                return out
        raise GitHubError(f"PR #{number} touches too many files to check", 422)

    def find_issue(self, repo, title, mark):
        """The number of an issue this App filed with exactly this title and last line, open or closed."""
        for i in self.read(
            f"repos/{repo}/issues?state=all&sort=created&direction=desc&per_page=100"
        ):
            if (
                i["user"]["login"] == BOT
                and i["title"] == title
                and (i["body"] or "").rstrip().splitlines()[-1:] == [mark]
            ):
                return i["number"]
        return None

    def open_issues(self, repo):
        """Every open issue, for a repository with more than the snapshot query returns."""
        out = []
        for page in range(1, 31):
            rows = self.read(
                f"repos/{repo}/issues?state=open&sort=created&direction=asc&per_page=100&page={page}"
            )
            out += [
                {
                    "number": i["number"],
                    "title": i["title"],
                    "body": i["body"] or "",
                    "created": i["created_at"],
                    "author": i["user"]["login"],
                    "labels": [x["name"] for x in i["labels"]],
                }
                for i in rows
                if "pull_request" not in i
            ]
            if len(rows) < 100:
                break
        return out

    def comments(self, repo, number):
        out = []
        for page in range(1, 31):
            rows = self.read(
                f"repos/{repo}/issues/{number}/comments?per_page=100&page={page}"
            )
            out += rows
            if len(rows) < 100:
                break
        return out

    # ---------- writes ----------

    def _call(self, method, path, auth, body=None):
        for key in ("title", "body", "commit_title", "commit_message"):
            leak = policy.leaked_secret(str((body or {}).get(key) or ""))
            if leak:
                error = GitHubError(
                    f"{method} {path}: not sent, the {key} contains {leak}", 422
                )
                error.secret = leak
                raise error
        req = urllib.request.Request(
            API + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
        )
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("User-Agent", "foreman")
        req.add_header("Authorization", "Bearer " + auth)
        ctx = ssl.create_default_context(cafile="/etc/ssl/cert.pem")
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=30) as r:
                return json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:300]
            retry = None
            if e.code in (403, 429) and (
                "rate limit" in text.lower() or e.headers.get("retry-after")
            ):
                retry = time.time() + int(e.headers.get("retry-after") or 60)
                if e.headers.get("x-ratelimit-remaining") == "0":
                    retry = int(e.headers["x-ratelimit-reset"])
            raise GitHubError(
                f"{method} {path}: HTTP {e.code} {text}", e.code, retry
            ) from None
        except OSError as e:  # no network, a timeout or a dropped reply
            raise GitHubError(f"{method} {path}: {e}") from None

    def _jwt(self):
        key = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEY_SERVICE, "-w"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if key.returncode:
            raise GitHubError(
                "the ops-assist App key is not readable from the Keychain"
            )
        now = int(time.time())
        head = (
            b64url(b'{"alg":"RS256","typ":"JWT"}')
            + "."
            + b64url(
                json.dumps(
                    {"iat": now - 60, "exp": now + 540, "iss": str(APP_ID)}
                ).encode()
            )
        )
        # The key goes to openssl through an inherited pipe, never a file or an argument.
        import os

        r, w = os.pipe()
        try:
            os.write(w, base64.b64decode(key.stdout.strip()))
        finally:
            os.close(w)
        try:
            sig = subprocess.run(
                ["/usr/bin/openssl", "dgst", "-sha256", "-sign", f"/dev/fd/{r}"],
                input=head.encode(),
                capture_output=True,
                pass_fds=(r,),
                timeout=20,
            )
        finally:
            os.close(r)
        if sig.returncode:
            raise GitHubError("could not sign the App token request")
        return head + "." + b64url(sig.stdout)

    def token(self, repo, **perms):
        """A one-hour token for one repository and only these permissions."""
        k = (repo, tuple(sorted(perms.items())))
        tok, until = self.tokens.get(k, (None, 0))
        if time.time() < until:
            return tok
        jwt = self._jwt()
        try:
            inst = self._call("GET", f"/repos/{repo}/installation", jwt)
            got = self._call(
                "POST",
                f"/app/installations/{inst['id']}/access_tokens",
                jwt,
                {"repositories": [repo.split("/")[1]], "permissions": perms},
            )
        except GitHubError as e:
            # 404: the App is not installed there. 422: it was not given one of these permissions.
            e.permission = e.status in (404, 422)
            raise
        self.tokens[k] = (got["token"], time.time() + 3000)
        return got["token"]

    def forget(self, names):
        """These names may stand for other repositories now, and a token works only for the one it was made for."""
        self.tokens = {k: v for k, v in self.tokens.items() if k[0] not in names}

    def create_pr(self, repo, branch, base, title, body):
        found = self.find_pr(repo, branch)
        if found and found["state"] == "open":
            return found["number"]
        tok = self.token(repo, pull_requests="write", contents="read")
        return self._call(
            "POST",
            f"/repos/{repo}/pulls",
            tok,
            {"title": title, "head": branch, "base": base, "body": body},
        )["number"]

    def merge(self, repo, number, sha, title, message=None):
        """Squash and merge. Without a message, GitHub writes one from the branch's commits."""
        tok = self.token(repo, contents="write", pull_requests="write")
        body = {
            "merge_method": "squash",
            "sha": sha,
            "commit_title": f"{title} (#{number})",
        }
        if message:
            body["commit_message"] = message
        return self._call("PUT", f"/repos/{repo}/pulls/{number}/merge", tok, body)[
            "sha"
        ]

    def comment(self, repo, number, body, key):
        """Post once: the hidden marker lets a retry see that an earlier try worked."""
        mark = f"<!-- foreman:{key} -->"
        if any(
            mark in (c.get("body") or "") and (c.get("user") or {}).get("login") == BOT
            for c in self.comments(repo, number)
        ):
            return
        self._call(
            "POST",
            f"/repos/{repo}/issues/{number}/comments",
            self.token(repo, issues="write", pull_requests="write"),
            {"body": body + "\n\n" + mark},
        )

    def label(self, repo, number, add=(), remove=()):
        tok = self.token(repo, issues="write", pull_requests="write")
        if add:
            self._call(
                "POST",
                f"/repos/{repo}/issues/{number}/labels",
                tok,
                {"labels": list(add)},
            )
        for name in remove:
            try:
                self._call(
                    "DELETE",
                    f"/repos/{repo}/issues/{number}/labels/{urllib.request.quote(name)}",
                    tok,
                )
            except GitHubError as e:
                if e.status != 404:
                    raise

    def create_issue(self, repo, title, body, labels=()):
        return self._call(
            "POST",
            f"/repos/{repo}/issues",
            self.token(repo, issues="write"),
            {"title": title, "body": body, "labels": list(labels)},
        )["number"]

    def close_issue(self, repo, number):
        self._call(
            "PATCH",
            f"/repos/{repo}/issues/{number}",
            self.token(repo, issues="write"),
            {"state": "closed"},
        )

    def delete_branch(self, repo, branch):
        tok = self.token(repo, contents="write")
        try:
            self._call("DELETE", f"/repos/{repo}/git/refs/heads/{branch}", tok)
        except GitHubError as e:
            if e.status not in (404, 422):
                raise

    # ---------- which Mac runs Foreman ----------

    def marker(self, repo):
        """(machine id, version) from the owner marker, or (None, None) when there is none."""
        try:
            f = self.read(f"repos/{repo}/contents/{MARKER_FILE}?ref={MARKER_BRANCH}")
        except GitHubError as e:
            if e.status == 404:
                return None, None
            raise
        try:
            return str(json.loads(base64.b64decode(f["content"]))["machine"]), f["sha"]
        except (ValueError, KeyError, TypeError):
            # The version is still good, so the owner can replace a broken file.
            return "", f["sha"]

    def set_marker(self, repo, machine, version):
        """Write the marker. GitHub refuses it when the file is no longer at this version, so only one Mac can win."""
        tok = self.token(repo, contents="write")
        if version is None:
            branch = self.read(f"repos/{repo}")["default_branch"]
            head = self.read(f"repos/{repo}/commits/{branch}")["sha"]
            try:
                self._call(
                    "POST",
                    f"/repos/{repo}/git/refs",
                    tok,
                    {"ref": f"refs/heads/{MARKER_BRANCH}", "sha": head},
                )
            except GitHubError as e:
                if e.status != 422:  # the branch is there already
                    raise
        text = json.dumps({"machine": machine}) + "\n"
        body = {
            "message": "Record which Mac runs Foreman",
            "content": base64.b64encode(text.encode()).decode(),
            "branch": MARKER_BRANCH,
        }
        if version:
            body["sha"] = version
        self._call("PUT", f"/repos/{repo}/contents/{MARKER_FILE}", tok, body)

    def remote(self, repo):
        return f"https://github.com/{repo}.git"


def rate_pause(stderr):
    """gh does not say when the limit resets, so wait ten minutes."""
    return time.time() + 600 if "rate limit" in stderr.lower() else None


def login(author):
    if not author:
        return "ghost"
    return author["login"] + (
        "[bot]"
        if author.get("__typename") == "Bot" and not author["login"].endswith("[bot]")
        else ""
    )


def rollup(r):
    state = (r or {}).get("state")
    return {
        None: "none",
        "SUCCESS": "success",
        "PENDING": "pending",
        "EXPECTED": "pending",
    }.get(state, "failure")
