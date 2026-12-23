"""One review through the OpenAI Responses API, run as a worker process: the prompt comes on stdin and events go to stdout.

The API key is read from the Keychain here and goes nowhere but the Authorization header. Nothing printed by this file
holds the key, an exception's message or the server's error text, any of which could repeat it."""

import email.utils
import http.client
import json
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

URL = "https://api.openai.com/v1/responses"
KEYCHAIN = [
    "/usr/bin/security",
    "find-generic-password",
    "-a",
    "foreman",
    "-s",
    "foreman-openai-api-key",
    "-w",
]
CREDIT = {
    "credit_balance_exhausted",
    "insufficient_quota",
    "organization_spend_limit_exceeded",
    "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded",
    "organization_usage_limit_exceeded",
}
INCOMPLETE = ("max_output_tokens", "content_filter")
TRIES = 3
MAX_TOKENS = 10_000_000  # far past any model; a larger count is a broken answer
MAX_WAIT = 60  # a longer Retry-After means another model should do this review
# These fail before anything is sent, so nothing can have been billed.
NEVER_SENT = (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)


class NoKey(Exception):
    pass


def keychain_key():
    try:
        r = subprocess.run(KEYCHAIN, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise NoKey() from None
    key = r.stdout.strip()
    # A header cannot hold spaces or line breaks, and the error for that would quote the key.
    if r.returncode or not re.fullmatch(r"[!-~]+", key):
        raise NoKey()
    return key


def https_post(url, headers, body, timeout):
    """(status, headers, body). http.client checks certificates and never follows a redirect."""
    u = urlsplit(url)
    conn = http.client.HTTPSConnection(
        u.hostname, context=ssl.create_default_context(), timeout=timeout
    )
    try:
        conn.request("POST", u.path, body, headers)
        r = conn.getresponse()
        return r.status, dict(r.getheaders()), r.read()
    finally:
        conn.close()


def fits(value, spec):
    """Whether value has the shape of one of our schemas, all the way down."""
    if "enum" in spec and value not in spec["enum"]:
        return False
    kind = spec.get("type")
    if kind == "object":
        return (
            isinstance(value, dict)
            and all(k in value for k in spec.get("required", []))
            and all(
                fits(value[k], s)
                for k, s in spec.get("properties", {}).items()
                if k in value
            )
        )
    if kind == "array":
        return isinstance(value, list) and all(fits(v, spec["items"]) for v in value)
    types = {"string": str, "integer": int, "boolean": bool}
    return kind not in types or isinstance(value, types[kind])


def retry_delay(status, headers, tried, now):
    """Seconds the server asks us to wait, or our own backoff."""
    ms = headers.get("retry-after-ms") if status == 503 else None
    after = headers.get("retry-after")
    try:
        if ms is not None:
            return max(0, float(ms) / 1000)
        if after is not None:
            if re.fullmatch(r"\d+(\.\d+)?", after.strip()):
                return float(after)
            return max(0, email.utils.parsedate_to_datetime(after).timestamp() - now)
    except ValueError:
        pass
    return 2.0**tried


def error_code(body):
    try:
        e = json.loads(body)["error"]
        codes = [str(e.get(k) or "") for k in ("code", "type")]
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""
    codes = [c for c in codes if re.fullmatch(r"[a-z0-9_]{1,60}", c)]
    return next((c for c in codes if c in CREDIT), codes[0] if codes else "")


def counts(usage):
    """The token counts the cost is worked out from, or None unless all of them are there and add up."""
    try:
        details = usage["input_tokens_details"]
        read, out = usage["input_tokens"], usage["output_tokens"]
        cached, written = details["cached_tokens"], details["cache_write_tokens"]
    except (KeyError, TypeError):
        return None
    if any(
        type(n) is not int or not 0 <= n <= MAX_TOKENS
        for n in (read, out, cached, written)
    ):
        return None
    if cached + written > read:
        return None
    return {
        "input_tokens": read,
        "input_tokens_details": {
            "cached_tokens": cached,
            "cache_write_tokens": written,
        },
        "output_tokens": out,
    }


def run(spec, text, key_reader, transport, sleep, clock, emit):
    """Make the call and report it as events. 0 when there is a result.

    What it cost is reported as api.usage, or api.unbilled when nothing can have been charged. With neither, the
    daemon keeps counting the call at its worst case."""
    key = None

    def holds_key(value):
        return bool(key) and json.dumps(key)[1:-1] in json.dumps(value)

    def send(event):
        # The last guard: whatever the server said, the key is not written to the run folder.
        if holds_key(event):
            event = {
                "type": "api.failed",
                "kind": "bad_output",
                "why": "OpenAI: an event was withheld",
            }
        emit(event)

    def fail(kind, why, billed=True):
        if not billed:
            send({"type": "api.unbilled"})
        send({"type": "api.failed", "kind": kind, "why": f"OpenAI: {why}"})
        return 1

    send({"type": "api.start"})
    try:
        key = key_reader()
    except NoKey:
        return fail("key", "no API key in the Keychain", billed=False)
    schema = Path(spec["schema"])
    wanted = json.loads(schema.read_text())
    body = json.dumps(
        {
            "model": spec["model"],
            "input": text,
            "reasoning": {"effort": spec["effort"]},
            "max_output_tokens": spec["max_output_tokens"],
            "store": False,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema.stem,
                    "strict": True,
                    "schema": wanted,
                }
            },
        }
    ).encode()
    if json.dumps(key)[1:-1].encode() in body:
        return fail("rejected", "the request holds the key", billed=False)
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    for tried in range(1, TRIES + 1):
        try:
            status, got, answer = transport(URL, headers, body, spec["timeout"])
        except NEVER_SENT as e:
            return fail("provider", type(e).__name__, billed=False)
        except (OSError, http.client.HTTPException) as e:
            # It may have been received and billed, so it is not sent again.
            return fail("provider", f"no answer ({type(e).__name__})")
        if status == 200:
            break
        got = {k.lower(): v for k, v in got.items()}
        code = error_code(answer)
        said = f"HTTP {status} {code}".strip()
        if code in CREDIT:
            return fail("credit", said, billed=False)
        if status in (401, 403, 404):
            return fail("auth", said, billed=False)
        overloaded = status == 503 and code == "server_is_overloaded"
        # Any other server error may come after the work was done and billed, so it is neither repeated nor
        # counted as free.
        if status == 408 or (status >= 500 and not overloaded):
            return fail("provider", said)
        if not overloaded and not (
            status == 429 and code in ("rate_limit_exceeded", "slow_down", "")
        ):
            kind = "provider" if status == 429 else "rejected"
            return fail(kind, said, billed=False)
        wait = retry_delay(status, got, tried, clock())
        if tried == TRIES or got.get("x-should-retry") == "false" or wait > MAX_WAIT:
            return fail("provider", said, billed=False)
        sleep(wait)
    try:
        reply = json.loads(answer)
        status = reply["status"]
        used = counts(reply.get("usage"))
        if used:
            send({"type": "api.usage", "usage": used})
        parts = [
            c
            for item in reply.get("output") or []
            if item.get("type") == "message"
            for c in item.get("content") or []
        ]
        if any(c.get("type") == "refusal" for c in parts):
            return fail("refusal", "the model refused")
        if status != "completed":
            reason = (reply.get("incomplete_details") or {}).get("reason")
            known = reason if reason in INCOMPLETE else "no known reason"
            return fail("incomplete", f"no full answer ({known})")
        result = json.loads(
            "".join(c["text"] for c in parts if c.get("type") == "output_text")
        )
    except (ValueError, KeyError, TypeError, AttributeError):
        return fail("bad_output", "the answer could not be read")
    if not fits(result, wanted):
        return fail("bad_output", "the answer has the wrong shape")
    if holds_key(result):
        return fail("bad_output", "the answer repeated the key")
    send({"type": "api.result", "result": result})
    return 0


def main(argv, key_reader=keychain_key, transport=https_post, sleep=time.sleep):
    lock = threading.Lock()

    def emit(event):
        with lock:
            print(json.dumps(event), flush=True)

    done = threading.Event()

    def beat():
        # A long review is silent, and a silent worker gets stopped.
        while not done.wait(30):
            emit({"type": "api.wait"})

    threading.Thread(target=beat, daemon=True).start()
    try:
        spec = json.loads(Path(argv[0]).read_text())
        text = sys.stdin.read()
        return run(spec, text, key_reader, transport, sleep, time.time, emit)
    except Exception as e:  # a traceback could quote a request header
        print(f"api review stopped: {type(e).__name__}", file=sys.stderr)
        return 1
    finally:
        done.set()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
