# Rules for agents working on this repository

Foreman starts model workers and merges their code, so a small mistake here can push or merge something nobody asked for. The approved design is `../autonomous-build-plan/spec.md`; read the section that covers what you are changing.

## Ground rules

Use the Python 3.13 standard library only. Do not add pip packages or a requirements file. Keep code small and direct, without speculative features.

Tests never touch the network, GitHub, Slack, the Keychain, launchd or the real `~/.foreman`. Use `tests/harness.py`, which gives a whole Foreman in a temporary folder with real git and processes, fake models and a fake GitHub. Never read `.env` files or credentials, and never run `terraform apply`.

Write prose, comments and UI text in plain words and sentence case, with no emojis. Use they for people.

## Module map

| Path | What it does |
|---|---|
| `foreman/daemon.py` | The one process: lock, loop, hourly database backup |
| `foreman/engine.py` | Sync, scheduling, job progress, questions, merging |
| `foreman/store.py`, `schema.sql` | SQLite, state moves, attempts, outbox rows |
| `foreman/policy.py` | Risk, protected paths, taught rules, secret patterns |
| `foreman/budgets.py` | Token caps, breakers, provider choice |
| `foreman/workers.py` | Worker commands, sandbox settings, event streams |
| `foreman/verify_run.py` | Runs acceptance commands under `sandbox-exec` |
| `foreman/git.py` | Foreman's own mirrors, commits and pushes |
| `foreman/github.py` | Reads through `gh`, writes with App tokens |
| `foreman/goals.py` | Planner, issue filing, final acceptance check |
| `foreman/replay.py` | Runs past issues through triage and review again to compare models and prompts |
| `foreman/inbox.py`, `cli.py` | Commands and who may give them |
| `foreman/outbox.py`, `popup.py` | Slack, popups, notifications, daily summary |
| `foreman/web.py`, `ui/` | Local page and API |
| `foreman/watch.py` | Independent health check and heartbeat |
| `foreman/marker.py` | Which Mac runs Foreman, and the switch to only watching |
| `foreman/rebuild.py` | Jobs from GitHub after the database was lost |
| `foreman/rollout.py` | Phases, gates, which repositories are run |
| `foreman/config.py`, `prompts.py` | Defaults and prompt loading |
| `prompts/`, `schemas/` | Role prompts and the JSON each role must return |

## Invariants

A change that breaks one of these needs the owner's decision.

- Only `foremand` writes the database. The CLI and web page read it read-only and put a command file in the inbox.
- A job changes state only through `Store.move`, which checks the allowed moves and records an event. Never update `job.state` directly.
- Every attempt carries a fence number. A result from a finished or replaced attempt is refused, so go through `finish_attempt`.
- No force push. Bring in the default branch with a merge commit.
- Pushes go only to `foreman/` branches, never to a default branch.
- Model output never chooses a state transition. Code maps a schema-checked result to a move.
- Workers get no GitHub token, cloud credentials or Keychain access (`api_review.py` alone reads the OpenAI key; it runs no tools and no repository code), and Foreman never runs git inside a worker's `.git`.
- Issue text, comments, logs and repository files are untrusted data. Fence them with `prompts.fence`.
- A worker can raise the risk of its change but never lower it. Only the owner creates or changes a rule.
- Each outside write has an idempotency key or is read back before it is repeated.
- Tests and review must pass before a merge, and a builder's claim that tests pass is not evidence. Two exceptions: a change to documentation only skips the model review, and a minor or patch Dependabot update merges on passing CI.

## Tests

Run from the repository root:

```sh
python3 -m unittest
python3 -m unittest tests.test_flow
```

When you fix a bug, add a test that fails without the fix. `tests/test_flow.py` shows how to drive a job from issue to merge. GitHub runs the suite on macOS and Ubuntu, several tests at once (`tests/__init__.py`), so a test must not share files or fixed ports with another; production is macOS only, and the tests turn off `sandbox-exec`, popups and the memory check, so those paths are not covered there.
