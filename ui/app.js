"use strict";
// All data from the server (issue titles, logs, model text) is untrusted. It only ever becomes text nodes.

const $ = (id) => document.getElementById(id);
let S = null; // last state from the server
let job = null; // {id, detail, log} for the job view
let lastOk = 0;
let error = "";
let token = "";
let signedOut = false;
let signInNote = "";
let loading = false;
let again = false;
const drafts = new Map(); // what the user typed, by field, so it survives moving between views
const busy = new Set(); // commands waiting for a reply

function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === false || v === null || v === undefined) continue;
    el.setAttribute(k, v === true ? "" : String(v));
  }
  for (const kid of kids.flat(Infinity)) {
    if (kid === false || kid === null || kid === undefined || kid === "") continue;
    el.append(kid instanceof Node ? kid : String(kid));
  }
  return el;
}

// ---------- patching the page in place, so focus, typing and scroll survive a refresh ----------

function same(a, b) {
  return a.nodeName === b.nodeName && (a.nodeType !== 1 || a.getAttribute("data-key") === b.getAttribute("data-key"));
}

function morph(old, next) {
  const want = [...next.childNodes];
  want.forEach((n, i) => {
    let cur = old.childNodes[i];
    if (!cur || !same(cur, n)) {
      const key = n.nodeType === 1 && n.getAttribute("data-key");
      const found = key && [...old.childNodes].slice(i).find((c) => same(c, n));
      if (!found) {
        old.insertBefore(n, cur || null);
        return;
      }
      old.insertBefore(found, cur);
      cur = found;
    }
    if (cur.nodeType !== 1) {
      if (cur.nodeValue !== n.nodeValue) cur.nodeValue = n.nodeValue;
      return;
    }
    for (const a of [...cur.attributes]) if (a.name !== "open" && !n.hasAttribute(a.name)) cur.removeAttribute(a.name);
    for (const a of n.attributes) if (a.name !== "open" && cur.getAttribute(a.name) !== a.value) cur.setAttribute(a.name, a.value);
    morph(cur, n);
  });
  while (old.childNodes.length > want.length) old.lastChild.remove();
}

// ---------- words ----------

const now = () => (S ? S.now + Math.round((Date.now() - lastOk) / 1000) : 0);

function span(seconds) {
  const s = Math.max(0, Math.round(seconds));
  if (s < 90) return s + " s";
  if (s < 5400) return Math.round(s / 60) + " min";
  if (s < 172800) return Math.round(s / 3600) + " h";
  return Math.round(s / 86400) + " days";
}
const ago = (at) => (at ? span(now() - at) + " ago" : "never");
const clock = (at) => new Date(at * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const count = (n) => {
  n = n || 0;
  if (n >= 1e6) return (n / 1e6).toFixed(n >= 1e7 ? 0 : 1) + "M";
  if (n >= 1e3) return Math.round(n / 1e3) + "k";
  return String(n);
};
const short = (name) => String(name || "").split("/").pop();
const plural = (n, word) => n + " " + word + (n === 1 ? "" : "s");

// A lamp is a shape plus a word, so the state never rests on color.
const LAMPS = {
  ok: ["done", "success", "succeeded", "pass", "merged", "closed", "active_rule"],
  work: ["building", "verifying", "reviewing", "fixing", "merging", "running", "starting", "pending", "needs_decision",
    "waiting", "specifying", "testing", "active", "half_open", "changes", "suspended"],
  bad: ["parked", "failure", "failed", "killed", "lost", "open", "error"],
};
function lamp(state, word) {
  const tone = Object.keys(LAMPS).find((k) => LAMPS[k].includes(state)) || "off";
  return h("span", { class: "state" }, h("span", { class: "lamp " + tone, "aria-hidden": "true" }),
    word || String(state || "unknown").replace("_", " "));
}

// ---------- pieces ----------

const link = (href, ...kids) => h("a", { href }, ...kids);
const jobLink = (id, ...kids) => link("#/job/" + id, ...kids);
const repoLink = (name) => link("#/repo/" + encodeURIComponent(name), short(name));
const github = (repo, kind, n) =>
  h("a", { href: "https://github.com/" + String(repo).split("/").map(encodeURIComponent).join("/") + "/" + kind + "/" + Number(n),
    target: "_blank", rel: "noreferrer noopener" }, (kind === "pull" ? "PR #" : "Issue #") + n);

function button(label, cmd, args, opts = {}) {
  return h("button", { type: "button", class: opts.kind, "data-cmd": cmd, "data-args": JSON.stringify(args),
    "data-confirm": opts.confirm, "data-key": opts.key || cmd + label,
    "aria-busy": busy.has(cmd + JSON.stringify(args)) ? "true" : null }, label);
}

const section = (key, title, ...kids) => h("section", { "data-key": key, class: "card" }, h("h2", null, title), ...kids);
const empty = (text) => h("p", { class: "soft" }, text);
const list = (rows, none) => (rows.length ? h("ul", { class: "rows" }, rows) : empty(none));
const row = (key, ...kids) => h("li", { "data-key": key }, ...kids);
const meta = (...parts) => h("div", { class: "meta" }, parts.filter(Boolean).map((p) => h("span", null, p)));

function bar(value, max, label) {
  const pct = max ? Math.min(100, Math.round((100 * value) / max)) : 0;
  return h("div", { class: "bar", role: "img", "aria-label": label }, h("i", { "data-w": pct }));
}

function table(key, heads, rows, none) {
  if (!rows.length) return empty(none);
  return h("div", { class: "scroll", "data-key": key, tabindex: "0", role: "group", "aria-label": key },
    h("table", null, h("thead", null, h("tr", null, heads.map((x) => h("th", { scope: "col" }, x)))),
      h("tbody", null, rows.map((cells) => h("tr", null, cells.map((c) => h("td", null, c)))))));
}

function jobRow(j, actions) {
  const a = j.attempt;
  return row("job" + j.id,
    h("div", { class: "title" }, jobLink(j.id, short(j.repo) + (j.issue_number ? " #" + j.issue_number : "") + " " + j.title)),
    meta(lamp(j.state), span(now() - j.state_since) + " in this state",
      a && a.role + " on " + a.provider, a && count(a.input_tokens + a.output_tokens) + " tokens",
      a && a.last_event_at && "last sign of life " + ago(a.last_event_at),
      j.risk === "high" && "high risk", j.pr_number && github(j.repo, "pull", j.pr_number)),
    j.why && h("p", { class: "why" }, j.why),
    j.wake_at && h("p", { class: "why" }, "Looks again " + (j.wake_at > now() ? "in " + span(j.wake_at - now()) : "now") + "."),
    actions && h("div", { class: "actions" }, actions));
}

const jobActions = (j) => [
  j.state !== "done" && button("Retry", "retry", { job: j.id }),
  j.state !== "parked" && j.state !== "done" && button("Stop", "park", { job: j.id },
    { confirm: "Stop job " + j.id + "? It will be parked until you retry it.", kind: "danger" }),
];

// Reverse teaching: the exact sentence shows beside the button that saves it.
function askNext(offer, target, repo) {
  const choice = (key, sentence, label, args) => sentence && h("div", { "data-key": key, class: "offer" },
    h("p", { class: "soft" }, "Saves the rule: " + sentence),
    button(label, "teach", { ...args, action: "ask" }, { key: "ask" + key + JSON.stringify(target) }));
  return h("div", { class: "actions" },
    choice("repo", offer.repo, "Ask me about these next time, this repository", { ...target, repo }),
    choice("all", offer.all, "Ask me about these next time, all repositories", target));
}

function questionCard(q) {
  const name = "next-" + q.id;
  const radio = (value, label, checked, sentence) =>
    h("label", { class: "choice", "data-key": value || "ask" },
      h("input", { type: "radio", name, value, checked }),
      h("span", null, label, sentence && h("span", { class: "sentence" }, "Saves the rule: " + sentence)));
  return h("li", { "data-key": "q" + q.id, class: "question", "data-question": q.id },
    h("div", { class: "meta" },
      h("span", null, lamp("needs_decision", "needs you")),
      q.repo && h("span", null, repoLink(q.repo)),
      q.job && h("span", null, jobLink(q.job, "job " + q.job)),
      q.pr && h("span", null, github(q.repo, "pull", q.pr)),
      h("span", null, "asked " + ago(q.asked_at))),
    h("p", { class: "ask" }, q.question),
    h("p", { class: "why" }, q.why + "."),
    h("div", { class: "actions" }, q.options.map((label, i) =>
      h("button", { type: "button", class: label === q.recommended ? "primary" : null, "data-answer": label,
        "data-key": "o" + i, "aria-busy": [...busy].some((b) => b.startsWith('answer{"decision":' + q.id + ",")) ? "true" : null },
        label + (label === q.recommended ? " (recommended)" : "")))),
    h("fieldset", null, h("legend", null, "Next time (category: " + q.category_text + ")"),
      radio("", "Ask me", true),
      q.rule_repo && radio("repo", "Decide these yourself next time, this repository", false, q.rule_repo),
      !q.guarded && radio("all", "Decide these yourself next time, all repositories", false, q.rule_all)));
}

const questions = () => (S.questions.length ? h("ul", { class: "rows" }, S.questions.map(questionCard)) : empty("Nothing needs you."));

const mergedRows = (rows) => rows.map((m) =>
  row("m" + m.job_id, h("div", { class: "title" }, jobLink(m.job_id, short(m.repo) + " " + m.title)),
    meta(lamp("merged"), m.pr_number && github(m.repo, "pull", m.pr_number), ago(m.at))));

function repoState(r) {
  if (r.paused) return lamp("suspended", "paused");
  return r.enabled ? lamp("success", "run by Foreman") : lamp("none", "watching only");
}
const ci = (state) => lamp(state || "none", { success: "CI passing", failure: "CI failing", pending: "CI running" }[state] || "no CI");

const select = (name, options, chosen) =>
  h("select", { name, id: name, "data-draft": name },
    options.map(([value, label]) => h("option", { value, "data-key": value, selected: value === chosen }, label)));
const field = (id, label, control) => h("div", { class: "field", "data-key": id }, h("label", { for: id }, label), control);

// ---------- views ----------

const views = {
  now() {
    const running = S.jobs.filter((j) => j.attempt);
    const rest = S.jobs.filter((j) => !j.attempt && j.state !== "needs_decision");
    const stuck = rest.filter((j) => j.state === "waiting" || j.state === "parked" || j.why);
    const queued = rest.filter((j) => !stuck.includes(j));
    return [
      section("questions", "Needs you", questions()),
      section("running", "Running", list(running.map((j) => jobRow(j)), "No workers are running.")),
      section("stuck", "Blocked or waiting", list(stuck.map((j) => jobRow(j, jobActions(j))), "Nothing is blocked.")),
      queued.length > 0 && section("queued", "Queued", list(queued.map((j) => jobRow(j)), "")),
      section("merged", "Recent merges", list(mergedRows(S.merged), "No merges yet.")),
      section("phase", "Phase " + S.stage.n + ": " + S.stage.name,
        list(S.stage.checks.map((c) => row(c.name,
          h("div", null, lamp(c.ok ? "success" : "none", c.ok ? "passed" : "not yet"), " " + c.name),
          meta("now " + (c.have === null ? "no data" : c.have), "needs " + c.need))), "No checks are left for this phase."),
        h("div", { class: "actions" }, S.paused
          ? button("Resume all", "resume", {}, { kind: "primary" })
          : button("Pause all", "pause", {}, { confirm: "Pause Foreman? Running work finishes and nothing new starts." }))),
    ];
  },

  repos() {
    const find = (drafts.get("find") || "").toLowerCase();
    const repos = S.repos.filter((r) => r.name.toLowerCase().includes(find));
    return [section("repos", "Repositories (" + S.repos.length + ")",
      field("find", "Filter by name", h("input", { id: "find", type: "search", "data-draft": "find", autocomplete: "off" })),
      list(repos.map((r) => row(r.name,
        h("div", { class: "title" }, repoLink(r.name)),
        meta(repoState(r), ci(r.main_ci), plural(r.issues, "open issue"), plural(r.prs, "open PR"),
          r.last_merge && "merged " + ago(r.last_merge), r.risk !== "normal" && r.risk + " risk"))), "No repositories to show."))];
  },

  repo(name) {
    const r = S.repos.find((x) => x.name === name);
    if (!r) return [section("missing", short(name), empty("Foreman has no data for this repository yet."))];
    const jobs = S.jobs.filter((j) => j.repo === name);
    const states = [...new Set(jobs.map((j) => j.state))];
    const goals = S.goals.filter((g) => g.repo === name);
    return [
      section("head", short(name), meta(name, r.private ? "private" : "public", repoState(r), ci(r.main_ci), r.risk + " risk"),
        r.paused && h("p", { class: "why" }, r.paused),
        h("div", { class: "actions" },
          r.enabled
            ? button("Stop running this repository", "enable", { repo: name, on: false },
              { confirm: "Go back to watching " + name + " only?" })
            : button("Let Foreman run this repository", "enable", { repo: name, on: true },
              { confirm: "Let Foreman open and merge work in " + name + "?", kind: "primary" }),
          r.paused ? button("Resume", "resume", { repo: name }) : button("Pause", "pause", { repo: name }),
          link("#/goals/" + encodeURIComponent(name), "Add a goal"))),
      section("jobs", "Jobs", states.length
        ? states.map((s) => h("div", { "data-key": s }, h("h3", null, s.replace("_", " ")),
          list(jobs.filter((j) => j.state === s).map((j) => jobRow(j, jobActions(j))), "")))
        : empty("No open jobs.")),
      section("prs", "Open pull requests", list(r.pr_list.map((p) => row("pr" + p.number,
        h("div", { class: "title" }, p.title), meta(github(name, "pull", p.number), ci(p.ci), p.author, p.draft && "draft"))),
        "No open pull requests.")),
      section("goals", "Goals", list(goals.map(goalRow), "No goals here.")),
      section("failures", "Recent failures", list(S.failures.filter((f) => f.repo === name).map((f) => row("f" + f.id,
        h("div", { class: "title" }, jobLink(f.job_id, f.title)),
        meta(lamp(f.state), f.role + " on " + f.provider, f.error_class, f.at && ago(f.at)))), "No recent failures.")),
      section("merged", "Recent merges", list(mergedRows(S.merged.filter((m) => m.repo === name)), "No recent merges.")),
    ];
  },

  job(id) {
    if (!job || job.id !== id) return [section("load", "Job " + id, empty("Loading."))];
    const j = job.detail;
    if (!j) return [section("load", "Job " + id, empty("There is no job " + id + "."))];
    const live = j.attempts.find((a) => a.state === "running" || a.state === "starting");
    const open = S.jobs.find((x) => x.id === j.id);
    return [
      section("head", j.title, meta(lamp(j.state), repoLink(j.repo), j.risk + " risk", "priority " + j.priority,
        j.issue_number && github(j.repo, "issues", j.issue_number), j.pr_number && github(j.repo, "pull", j.pr_number),
        j.branch),
        open && open.why && h("p", { class: "why" }, open.why),
        j.state !== "done" && h("div", { class: "actions" },
          jobActions(j),
          button("Retry with the other provider", "retry", { job: j.id, switch: true })),
        j.state !== "done" && h("form", { "data-form": "priority", "data-job": j.id, "data-key": "prio", class: "inline" },
          field("priority", "Priority (lower runs first)",
            h("input", { id: "priority", name: "priority", type: "number", value: j.priority, min: 0, max: 100, "data-draft": "priority" + j.id })),
          h("button", { type: "submit" }, "Set priority"))),
      section("log", live ? "Live log" : "Last log", job.log
        ? h("pre", { id: "log", tabindex: "0", "aria-label": "Log tail" }, job.log)
        : empty("No log for this job yet.")),
      (j.summary || j.plan || j.diagnosis || j.body) && section("about", "About",
        [["Summary", j.summary], ["Plan", j.plan], ["Diagnosis", j.diagnosis], ["Request", j.body]].filter(([, v]) => v).map(([k, v]) =>
          h("details", { "data-key": k, open: k !== "Request" }, h("summary", null, k),
            h("div", { class: "pre" }, typeof v === "string" ? v : JSON.stringify(v, null, 2))))),
      section("checks", "Acceptance and files",
        list(j.acceptance.map((c, i) => row("a" + i, h("code", null, c))), "No acceptance commands yet."),
        j.files.length > 0 && meta(...j.files)),
      section("attempts", "Attempts", list(j.attempts.map((a) => row("t" + a.id,
        h("div", { class: "title" }, "Attempt " + a.id + ": " + a.role),
        meta(lamp(a.state), a.provider + " " + a.model, a.error_class, "started " + clock(a.started_at),
          a.ended_at && "took " + span(a.ended_at - a.started_at),
          count(a.input_tokens) + " in, " + count(a.cached_tokens) + " cached, " + count(a.output_tokens) + " out"),
        a.result_json && h("details", null, h("summary", null, "Result"), h("div", { class: "pre" }, a.result_json)))), "No attempts yet.")),
      section("reviews", "Reviews", list(j.reviews.map((v) => {
        let findings = [];
        try { findings = JSON.parse(v.findings_json); } catch (e) { findings = []; }
        return row(v.head_sha, meta(lamp(v.verdict), "commit " + v.head_sha.slice(0, 10)),
          list((Array.isArray(findings) ? findings : []).map((f, i) => row("n" + i,
            h("div", { class: "title" }, [f.priority, f.file, f.line].filter(Boolean).join(" ")),
            h("p", null, f.problem), f.fix && h("p", { class: "why" }, "Fix: " + f.fix))), "No findings."));
      }), "No reviews yet.")),
      j.decisions.length > 0 && section("decisions", "Questions and decisions", list(j.decisions.map((d) => row("d" + d.id,
        h("div", { class: "title" }, d.question),
        meta(d.answer ? "answer: " + d.answer : "open", d.decided_by && "by " + d.decided_by), d.reason && h("p", { class: "why" }, d.reason),
        d.ask_next && askNext(d.ask_next, { decision: d.id }, j.repo))), "")),
      j.ask_next.length > 0 && section("asknext", "Ask me about these",
        list(j.ask_next.map((o) => row(o.category, askNext(o, { category: o.category }, j.repo))), "")),
      section("timeline", "Timeline", list(j.events.map((e, i) => row("e" + (j.events.length - i),
        h("div", null, h("strong", null, e.kind.replace(/_/g, " ")), " ", h("span", { class: "soft" }, clock(e.at))),
        h("div", { class: "data" }, eventText(e.data_json)))), "Nothing has happened yet.")),
    ];
  },

  goals(preset) {
    const names = S.repos.map((r) => [r.name, r.name]);
    return [
      section("new", "Start a goal",
        h("form", { "data-form": "goal", "data-key": "goalform" },
          field("repo", "Repository", select("repo", [["", "Choose a repository"], ...names], preset || "")),
          field("text", "What should be built",
            h("textarea", { id: "text", name: "text", rows: 6, required: true, "data-draft": "text",
              placeholder: "A short prompt, or paste a whole spec" })),
          field("upload", "Or load a spec file", h("input", { id: "upload", type: "file", accept: ".md,.txt,text/*" })),
          h("button", { type: "submit", class: "primary" }, "Start goal"))),
      section("goals", "Goals", list(S.goals.map(goalRow), "No goals yet.")),
    ];
  },

  questions() {
    return [
      section("open", "Open questions", questions()),
      section("decided", "Decided", list(S.decided.map((d) => row("d" + d.id,
        h("div", { class: "title" }, d.question),
        meta(d.repo && repoLink(d.repo), "answer: " + d.answer, "by " + d.decided_by, d.rule_id && "rule " + d.rule_id,
          ago(d.answered_at)),
        d.reason && h("p", { class: "why" }, d.reason),
        d.ask_next && askNext(d.ask_next, { decision: d.id }, d.repo))), "No decisions yet.")),
    ];
  },

  rules() {
    const cats = Object.entries(S.categories);
    return [
      section("rules", "Rules", list(S.rules.map((r) => {
        const used = S.decided.filter((d) => d.rule_id === r.id).slice(0, 5);
        return row("r" + r.id,
          h("p", { class: "ask" }, r.text),
          meta(lamp(r.state === "active" ? "success" : r.state, r.state), "used " + plural(r.used_count, "time"), "added by " + r.created_by),
          r.guidance && h("p", { class: "why" }, r.guidance),
          used.length > 0 && h("details", null, h("summary", null, "Recent examples"),
            list(used.map((d) => row("u" + d.id, d.question + " Answer: " + d.answer)), "")),
          h("div", { class: "actions" },
            r.state === "active"
              ? button("Suspend", "rule", { rule: r.id, state: "suspended" })
              : button("Activate", "rule", { rule: r.id, state: "active" }),
            button("Remove", "rule", { rule: r.id, state: "removed" }, { confirm: "Remove this rule? " + r.text, kind: "danger" })));
      }), "No rules yet. Answer a question with a next time choice to add one.")),
      section("add", "Add a rule",
        h("form", { "data-form": "teach", "data-key": "teachform" },
          field("category", "About", select("category", cats)),
          field("action", "What Foreman does", select("action", [["ask", "Always ask me"], ["decide", "Decide it itself"]])),
          field("where", "Where", select("where", [["", "Every repository"], ...S.repos.map((r) => [r.name, r.name])])),
          field("guidance", "Guidance (optional)", h("input", { id: "guidance", name: "guidance", "data-draft": "guidance" })),
          h("button", { type: "submit", class: "primary" }, "Add rule"))),
    ];
  },

  usage() {
    const day = Math.floor(now() / 86400) * 86400;
    const sum = (key) => {
      const out = new Map();
      for (const u of S.usage) {
        const k = key(u);
        const v = out.get(k) || { tokens: 0, runs: 0 };
        out.set(k, { tokens: v.tokens + (u.tokens || 0), runs: v.runs + u.runs });
      }
      return [...out];
    };
    const ranked = (key, title, fn) => {
      const rows = sum(fn).sort((a, b) => b[1].tokens - a[1].tokens);
      const max = rows.length ? rows[0][1].tokens : 0;
      return section(key, title, table(title, [title.replace("By ", ""), "Tokens", "Runs", "Share"],
        rows.map(([k, v]) => [k, count(v.tokens), v.runs, bar(v.tokens, max, count(v.tokens) + " tokens")]), "No runs in 14 days."));
    };
    const days = sum((u) => u.day + " " + u.provider).sort((a, b) => b[0].localeCompare(a[0]));
    const most = Math.max(0, ...days.map(([, v]) => v.tokens));
    return [
      section("caps", "Today", meta("Counts reset in " + span(day + 86400 - now()) + " (midnight UTC)"),
        list(S.providers.map((p) => row(p.name,
          h("div", { class: "title" }, p.name),
          meta(count(p.used) + " of " + count(p.daily_token_cap) + " tokens",
            Math.round((100 * p.used) / (p.daily_token_cap || 1)) + "%", plural(p.running, "running worker"), p.auth_mode + " sign-in",
            p.cap_usd != null && "$" + p.spent_usd.toFixed(2) + " of $" + p.cap_usd + " this period"),
          bar(p.used, p.daily_token_cap, p.name + " used " + count(p.used) + " of " + count(p.daily_token_cap)),
          h("form", { "data-form": "cap", "data-provider": p.name, class: "inline" },
            field("cap-" + p.name, "Daily token cap",
              h("input", { id: "cap-" + p.name, name: "tokens", type: "number", min: 0, step: 1, required: true,
                value: p.daily_token_cap, "data-draft": "cap-" + p.name })),
            h("button", { type: "submit" }, "Set cap")))), "No providers yet.")),
      section("days", "By day", table("By day", ["Day (UTC)", "Provider", "Tokens", "Share"],
        days.map(([k, v]) => {
          const [at, provider] = k.split(" ");
          return [new Date(at * 1000).toISOString().slice(0, 10), provider, count(v.tokens), bar(v.tokens, most, count(v.tokens) + " tokens")];
        }), "No runs in 14 days.")),
      ranked("roles", "By role", (u) => u.role),
      ranked("byrepo", "By repository", (u) => short(u.repo) || "goal planning"),
    ];
  },

  health() {
    const x = S.health;
    const line = (name, ok, value) => row(name, h("div", { class: "title" }, name), h("div", null, lamp(ok ? "success" : "failure", ok ? "good" : "needs a look")),
      meta(value));
    const watch = x.watch && x.watch.problems && x.watch.problems.length ? x.watch.problems.join("; ") : "";
    return [
      section("health", "Health", list([
        line("Main loop", now() - x.last_tick < 60, "last ran " + ago(x.last_tick)),
        line("GitHub sync", now() - x.last_sync < x.sync_seconds * 2, "last read " + ago(x.last_sync)),
        line("GitHub errors", !x.github_error, x.github_error || "none"),
        line("GitHub requests left", x.github_remaining !== 0, x.github_remaining ?? "unknown"),
        line("Backups", now() - x.last_backup < 7200, "last one " + ago(x.last_backup)),
        line("Messages to you", !x.undelivered, plural(x.undelivered, "message") + " not yet delivered"),
        line("Watcher", !watch && !!x.watch, x.watch ? watch || "no problems, checked " + ago(x.watch.at) : "has not reported"),
      ], "")),
      section("breakers", "Providers", list(S.providers.map((p) => row(p.name,
        h("div", { class: "title" }, p.name),
        meta(lamp(p.breaker === "closed" ? "success" : p.breaker, { closed: "working", open: "stopped", half_open: "testing" }[p.breaker]),
          p.open_until && p.open_until > now() && "tries again in " + span(p.open_until - now())),
        h("div", { class: "actions" }, button("Run canary", "canary", { provider: p.name })))), "No providers yet.")),
      section("errors", "Recent errors", list(x.errors.map((e, i) => row("e" + e.at + e.kind + i,
        h("div", null, h("strong", null, e.kind.replace(/_/g, " ")), " ", h("span", { class: "soft" }, clock(e.at))),
        h("div", { class: "data" }, eventText(e.data_json)))), "No recent errors.")),
    ];
  },
};

function eventText(json) {
  try {
    return Object.entries(JSON.parse(json)).filter(([, v]) => v !== null && v !== "")
      .map(([k, v]) => k + ": " + (typeof v === "object" ? JSON.stringify(v) : v)).join(", ");
  } catch (e) {
    return json;
  }
}

function goalRow(g) {
  const jobs = S.jobs.filter((j) => j.goal_id === g.id);
  const running = g.state !== "done" && g.state !== "parked";
  return row("g" + g.id,
    h("div", { class: "title" }, "Goal " + g.id + ": " + g.prompt.split("\n")[0].slice(0, 160)),
    meta(lamp(g.state), repoLink(g.repo), g.done + " of " + plural(g.jobs, "job") + " done",
      g.rounds && plural(g.rounds, "test round"), "started " + ago(g.created_at)),
    g.jobs > 0 && bar(g.done, g.jobs, g.done + " of " + g.jobs + " jobs done"),
    g.result && h("p", { class: "why" }, g.result),
    h("details", null, h("summary", null, "Request and open jobs"), h("div", { class: "pre" }, g.prompt),
      list(jobs.map((j) => jobRow(j)), "No open jobs.")),
    running && h("div", { class: "actions" }, button("Stop goal", "stop_goal", { goal: g.id },
      { confirm: "Stop goal " + g.id + "? Its unfinished jobs are parked.", kind: "danger" })));
}

// ---------- drawing ----------

function route() {
  const [, name = "now", ...rest] = location.hash.split("/");
  let arg = rest.join("/");
  try { arg = decodeURIComponent(arg); } catch (e) { arg = ""; }
  if (name === "job") return ["job", Number(arg)];
  return [views[name] ? name : "now", arg];
}

function signInScreen() {
  return h("div", null, section("signin", "Not signed in",
    h("p", null, "Open Foreman from the Mac: ", h("code", null, "foreman open")),
    h("p", { class: "soft" }, "For a phone, run ", h("code", null, "foreman open --phone --print"), " and open the link there."),
    signInNote && h("p", { class: "why" }, signInNote)));
}

function banner() {
  const problems = [];
  if (error) problems.push("Cannot reach Foreman's page server: " + error + ".");
  if (S && Date.now() - lastOk > 60000) problems.push("This data is " + span((Date.now() - lastOk) / 1000) + " old.");
  if (S && now() - S.health.last_tick > 60)
    problems.push("Stale data: Foreman's main loop " + (S.health.last_tick ? "last ran " + ago(S.health.last_tick) : "has not run yet") + ".");
  if (S && S.health.last_sync && now() - S.health.last_sync > S.health.sync_seconds * 2)
    problems.push("Stale data: GitHub was last read " + ago(S.health.last_sync) + ".");
  if (S && S.paused) problems.push("Foreman is paused " + S.paused + ".");
  if (S && S.standby) problems.push("This Mac is only watching: " + S.standby + ".");
  const el = $("banner");
  const text = problems.join(" ");
  if (el.textContent !== text) el.textContent = text;
  el.hidden = !text;
}

function summary() {
  if (!S) return;
  const running = S.jobs.filter((j) => j.attempt).length;
  const waiting = S.jobs.filter((j) => j.state === "waiting" || j.state === "parked").length;
  const next = h("div", null,
    h("span", null, running + " running"), h("span", null, waiting + " waiting"),
    h("span", null, link("#/questions", S.questions.length + (S.questions.length === 1 ? " needs you" : " need you"))),
    S.providers.map((p) => h("span", null, p.name + " " + Math.round((100 * p.used) / (p.daily_token_cap || 1)) + "%")),
    h("span", null, "loop " + ago(S.health.last_tick)), h("span", null, "sync " + ago(S.health.last_sync)));
  morph($("summary"), next);
}

function render() {
  $("nav").hidden = signedOut;
  if (signedOut) {
    $("banner").hidden = true;
    $("toast").hidden = true;
    $("summary").replaceChildren();
    morph($("view"), signInScreen());
    return;
  }
  banner();
  summary();
  const [name, arg] = route();
  for (const a of $("nav").children) {
    const here = a.getAttribute("href") === "#/" + (name === "repo" ? "repos" : name === "job" ? "now" : name);
    if (here) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  }
  const view = $("view");
  if (!S) {
    morph(view, h("div", null, empty(error ? "No data. Trying again." : "Loading.")));
    return;
  }
  const log = $("log");
  const follow = !log || log.scrollHeight - log.scrollTop - log.clientHeight < 40;
  morph(view, h("div", null, views[name](arg).filter(Boolean)));
  for (const el of view.querySelectorAll("[data-w]")) el.style.width = el.dataset.w + "%";
  for (const el of view.querySelectorAll("[data-draft]")) {
    const saved = drafts.get(el.dataset.draft);
    if (saved !== undefined && el !== document.activeElement && el.value !== saved) el.value = saved;
  }
  if (follow && $("log")) $("log").scrollTop = $("log").scrollHeight;
}

// ---------- talking to the server ----------

async function get(path) {
  const res = await fetch(path, { signal: AbortSignal.timeout(20000) });
  const body = await res.json();
  if (res.status === 401) signOut();
  if (!res.ok && res.status !== 404) throw new Error(body.error || "status " + res.status);
  return res.ok ? body : null;
}

// Forget everything read so far; nothing stays on screen for someone who is not signed in.
function signOut() {
  signedOut = true;
  S = null;
  job = null;
  token = "";
  drafts.clear();
  $("view").replaceChildren();
}

async function load() {
  if (signedOut) return render();
  if (loading) {
    again = true;
    return;
  }
  loading = true;
  try {
    S = await get("/api/state");
    lastOk = Date.now();
    const [name, id] = route();
    if (name === "job") {
      const detail = await get("/api/job/" + id);
      const latest = detail && detail.attempts[0];
      const log = latest ? (await get("/api/log/" + latest.id)).text : "";
      job = { id, detail, log };
    }
    error = "";
  } catch (e) {
    error = e.message;
  }
  loading = false;
  render();
  if (again) {
    again = false;
    load();
  }
}

function toast(text, bad) {
  const el = $("toast");
  el.textContent = text;
  el.classList.toggle("bad", !!bad);
  el.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { el.hidden = true; }, 9000);
}

async function post(cmd, args) {
  const res = await fetch("/api/command", {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Foreman-Token": token },
    body: JSON.stringify({ cmd, args }),
    signal: AbortSignal.timeout(30000),
  });
  return [res.status, await res.json()];
}

async function send(cmd, args) {
  const id = cmd + JSON.stringify(args);
  if (busy.has(id)) return false;
  busy.add(id);
  toast("Sending.");
  render();
  let out;
  let status;
  try {
    if (!token) token = (await get("/api/token")).token;
    [status, out] = await post(cmd, args);
    if (status === 403) { // the server restarted and has a new token
      token = (await get("/api/token")).token;
      [status, out] = await post(cmd, args);
    }
  } catch (e) {
    out = { ok: false, text: "Not sent: " + e.message };
  }
  busy.delete(id);
  if (status === 403) load(); // a lost session shows the sign-in screen
  if (out.confirm && !args.confirmed) {
    $("toast").hidden = true;
    render();
    return window.confirm(out.text) ? send(cmd, { ...args, confirmed: true }) : false;
  }
  toast(out.text, !out.ok);
  load();
  return out.ok;
}

document.addEventListener("click", (event) => {
  const el = event.target.closest("button");
  if (!el) return;
  if (el.dataset.cmd) {
    if (el.dataset.confirm && !window.confirm(el.dataset.confirm)) return;
    send(el.dataset.cmd, JSON.parse(el.dataset.args));
  } else if (el.dataset.answer !== undefined) {
    const card = el.closest("[data-question]");
    const next = card.querySelector("input[type=radio]:checked");
    const args = { decision: Number(card.dataset.question), label: el.dataset.answer };
    if (next && next.value) args.next_time = next.value;
    send("answer", args);
  }
});

document.addEventListener("submit", async (event) => {
  const form = event.target;
  event.preventDefault();
  const f = Object.fromEntries(new FormData(form));
  if (form.dataset.form === "goal") {
    if (!f.repo || !f.text.trim()) return toast("Choose a repository and say what to build.", true);
    if (await send("goal", { repo: f.repo, text: f.text })) {
      drafts.delete("text");
      const box = $("text");
      if (box) box.value = "";
    }
  } else if (form.dataset.form === "teach") {
    const args = { category: f.category, action: f.action, guidance: f.guidance.trim() };
    if (f.where) args.repo = f.where;
    if (await send("teach", args)) {
      drafts.delete("guidance");
      const box = $("guidance");
      if (box) box.value = "";
    }
  } else if (form.dataset.form === "cap") {
    if (await send("cap", { provider: form.dataset.provider, tokens: Number(f.tokens) })) drafts.delete("cap-" + form.dataset.provider);
  } else if (form.dataset.form === "priority") {
    if (await send("priority", { job: Number(form.dataset.job), priority: Number(f.priority) })) drafts.delete("priority" + form.dataset.job);
  }
});

document.addEventListener("input", (event) => {
  const el = event.target;
  if (!el.dataset.draft) return;
  drafts.set(el.dataset.draft, el.value);
  if (el.id === "find") render();
});

document.addEventListener("change", async (event) => {
  const el = event.target;
  if (el.id !== "upload" || !el.files[0]) return;
  if (el.files[0].size > 500000) return toast("That file is too large. The limit is 500 kB.", true);
  const text = await el.files[0].text();
  drafts.set("text", text);
  $("text").value = text;
});

// The hash is the router, so the skip link must not change it.
$("skip").addEventListener("click", (event) => {
  event.preventDefault();
  $("view").focus();
});

window.addEventListener("hashchange", async () => {
  if (location.hash.startsWith("#code=")) await signIn(location.hash.slice(6));
  $("view").replaceChildren();
  render();
  $("view").focus({ preventScroll: true });
  window.scrollTo(0, 0);
  load();
});

// The code travels in the fragment, which no server or log sees. Drop it from the address bar at once.
async function signIn(code) {
  history.replaceState(null, "", "/#/now");
  try {
    const res = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ code }),
    });
    if (res.ok) signedOut = false;
    else signInNote = (await res.json()).text;
  } catch (e) {
    signInNote = "Could not sign in: " + e.message;
  }
}

async function start() {
  if (location.hash.startsWith("#code=")) await signIn(location.hash.slice(6));
  render();
  await load();
  listen();
}

function listen() {
  if (signedOut) return void setTimeout(listen, 10000);
  const events = new EventSource("/api/events");
  events.onmessage = load;
  events.onerror = () => {
    if (events.readyState === EventSource.CLOSED) setTimeout(listen, 10000);
  };
}

start();
setInterval(load, 15000);
setInterval(() => { if (!signedOut) banner(); }, 5000);
