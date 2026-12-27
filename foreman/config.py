"""Settings: defaults here, overrides in $FOREMAN_HOME/config.json."""

import json
import os
from pathlib import Path

HOME = Path(os.environ.get("FOREMAN_HOME", Path.home() / ".foreman"))

DEFAULTS = {
    "owner": "kennylhilljr",
    # "Name <email>" added as co-author to every commit Foreman makes for a job, and to its merges. Empty adds nobody.
    "co_author": "",
    "trusted_openers": ["openclaw-ops-assist[bot]", "skills-freshness[bot]"],
    "skip_repos": [
        "integrations-core",
        "PowerShell",
        "my-research-mcp",
        "my-research-mcp-server",
        "Agent-Engineers",
        "Directory",
    ],
    "owner_ids": {"slack": [], "tailscale": []},
    "max_workers": 4,
    "max_verify": 2,
    "repo_max_active": 2,
    "load_factor": 1.5,
    "min_free_mb": 3000,
    "worker_max_mb": 6144,
    # A day under this many tokens is never a usage spike, however quiet the week before it was.
    "spike_min_tokens": 50_000_000,
    # Where the file that says which Mac runs Foreman is kept. Empty turns the check off.
    "marker_repo": "kennylhilljr/foreman",
    "sync_seconds": 180,
    "start_timeout": 90,
    "silence_timeout": 600,
    "role_timeout": {
        "builder": 5400,
        "reviewer": 1200,
        "triage": 1200,
        "planner": 3600,
        "decider": 900,
        "doctor": 900,
        "tester": 3600,
        "verify": 2700,
        "canary": 300,
    },
    "state_limit": {
        "ready": 14400,
        "building": 7200,
        "verifying": 5400,
        "reviewing": 3600,
        "fixing": 7200,
        "merging": 5400,
    },
    "token_cap": {
        "builder": 12_000_000,
        "reviewer": 1_500_000,
        "rereview": 600_000,
        "triage": 1_500_000,
        "planner": 6_000_000,
        "decider": 800_000,
        "doctor": 800_000,
        "tester": 6_000_000,
        "canary": 200_000,
    },
    "max_fix_rounds": 2,
    "providers": {
        "claude": {
            "auth_mode": "plan",
            "max_workers": 4,
            "daily_token_cap": 400_000_000,
        },
        "codex": {"auth_mode": "plan", "max_workers": 2, "daily_token_cap": 60_000_000},
        # Reviews only, paid per call from API credits. Off until config.json turns it on.
        "openai": {
            "enabled": False,
            "auth_mode": "api",
            "max_workers": 2,
            "daily_token_cap": 20_000_000,
            "cap_usd": 130,
            "period_day": 13,
            "effort": "medium",
            "max_output_tokens": 32_000,
            # UTF-8 bytes, which for code is about characters. At four bytes a token this is far under the
            # long-context price; the cap still allows for that price when the text could reach it.
            "max_input_chars": 600_000,
            "timeout": 900,
            "usd_per_million": {
                "input": 8,
                "cached_input": 0.40,
                "cache_write": 10,
                "output": 40,
            },
            "long_context_over": 272_000,
            "usd_per_million_long": {
                "input": 16,
                "cached_input": 0.80,
                "cache_write": 20,
                "output": 60,
            },
        },
    },
    "prefer": ["claude", "codex"],
    "models": {
        "claude": {
            "default": "claude-sonnet-5-6",
            "planner": "claude-opus-5-6",
            "decider": "claude-opus-5-6",
            "tester": "claude-opus-5-6",
            "builder_high": "claude-opus-5-6",
        },
        "codex": {"default": "gpt-5.6-sol"},
        "openai": {"default": "gpt-6.3-astra"},
    },
    "bin": {
        "claude": str(Path.home() / ".local/bin/claude"),
        "codex": "codex",
        "gh": "gh",
        "git": "git",
        "openclaw": "openclaw",
    },
    "path": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "slack_channel": "",
    "repos": {},
    "web_port": 8790,
    "sandbox": True,
}


def merge(a, b):
    out = dict(a)
    for k, v in b.items():
        out[k] = (
            merge(out[k], v)
            if isinstance(v, dict) and isinstance(out.get(k), dict)
            else v
        )
    return out


def load(home=None):
    path = Path(home or HOME) / "config.json"
    extra = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(extra, dict):
        raise ValueError(f"{path} must hold a JSON object")
    cfg = merge(DEFAULTS, extra)
    cfg["home"] = str(home or HOME)
    return cfg
