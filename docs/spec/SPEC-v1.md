---
title: "Foreman technical specification"
type: spec
version: 1
status: draft
owner: "kennylhilljr"
artifact_type: technical-specification
parent: "../prd/PRD-v1.md"
date: 2026-12-24
---

# Foreman technical specification (v1)

Status: Draft, awaiting the owner's approval.

This document describes how Foreman works at commit `c13d8a4`, and how the parts that are missing should be built. Requirement ids (FR, NFR, INV) are defined in the [requirements](../prd/PRD-v1.md).

It follows the owner's spec-driven development standard, version 3. Left out because one person runs one Mac: a separate low-level design, a separate test plan, capacity planning, service levels, support rotas and data residency.

Unless a passage is marked Proposed or In progress, it describes code that exists. Module and function names refer to files in `foreman/`.

## 1. Overview

Foreman is one Python 3.13 program with a SQLite database. A loop reads GitHub, moves jobs from state to state, and starts model processes to do bounded pieces of work. Ordinary code makes every state change. A model returns a result inside one attempt, and code decides whether to accept it.

Three services run on the Mac under launchd:

| Service | Entry point | Job |
| --- | --- | --- |
| `foremand` | `daemon.main` | The loop. The only process that writes the database |
| `foreman-web` | `web.py` | The page and its API on `127.0.0.1:8790`. Reads the database, and writes commands to an inbox folder |
| `foreman-watch` | `watch.py` | Runs every minute. Checks that the loop is moving, restarts it, and alerts the owner |

```mermaid
flowchart LR
  owner[Owner] -->|command line, page, Slack| inbox[Inbox folder]
  inbox --> loop[foremand loop]
  github[GitHub] -->|reads every 180 s| loop
  loop -->|pull requests, reviews, merges| github
  loop <--> db[(SQLite)]
  loop --> workers[Claude and Codex workers]
  loop --> api[OpenAI review call]
  loop --> verify[Test commands in a sandbox]
  loop --> outbox[Outbox: Slack or Mac window]
  outbox --> owner
  watch[foreman-watch] -->|restart, alert| loop
  watch -.->|when configured| aws[AWS heartbeat]
```

## 2. Decisions

| ID | Decision | Reason | Basis |
| --- | --- | --- | --- |
| ADR-1 | Code runs the control loop; no model does | Scheduling and alerts must work when every model is down | Decided |
| ADR-2 | Python standard library and SQLite only | One host and about ten workers do not need a workflow engine or a server database | Decided |
| ADR-3 | One process writes the database; everything else sends commands as files | Two writers could make two decisions about one job | Decided |
| ADR-4 | Claude and Codex run as headless command line programs on the owner's plans, without the owner's personal settings | Loading a full personal setup made each review very large | Decided |
| ADR-5 | GitHub writes use short-lived GitHub App tokens; reads use the owner's `gh` login | The App has a narrow set of rights, and a worker never sees either | Decided |
| ADR-6 | GPT-6.3 Astra reviews first when it is on; Claude and Codex stay as fallback | An API reviewer uses none of the plan limits | Decided, after the design |
| ADR-7 | AWS holds an alarm and a backup bucket, no server | The alarm has to work when the Mac is off | Decided |
| ADR-8 | A merge commit brings the default branch into a job branch; nothing is rebased | A review can stand when only the default branch moved | Proposed (as built) |

## 3. Modules

| Module | Holds |
| --- | --- |
| `engine.py` | The loop and all job transitions: sync, attempts, CI checks, reviews, merges, Dependabot updates, limits |
| `goals.py` | Planning a goal, checking the plan, filing issues, the final acceptance test |
| `store.py`, `schema.sql` | Tables, allowed state moves, transactions, and an event row for each change |
| `workers.py` | Command lines, sandbox settings and event parsing for each provider |
| `verify_run.py` | Runs acceptance commands under `sandbox-exec` |
| `api_review.py` | One review through the OpenAI Responses API, as a worker process |
| `budgets.py` | Provider breakers, daily token caps, the dollar cap |
| `policy.py` | Risk from paths, protected paths, secret patterns, taught rules |
| `git.py`, `github.py` | Mirrors, checkouts and pushes; GitHub reads and writes |
| `inbox.py`, `outbox.py`, `popup.py` | Commands in; messages out; the Mac question window |
| `marker.py` | The file in GitHub that says which Mac runs Foreman |
| `rebuild.py` | Jobs from GitHub after the database was lost |
| `rollout.py` | Phases and their gates |
| `replay.py` | Past issues run again through triage and review, to compare models and prompts |
| `cli.py`, `web.py`, `watch.py`, `daemon.py`, `config.py`, `prompts.py` | Entry points, settings and prompt loading |

Prompts for the model roles are in `prompts/`, the JSON schemas for their answers in `schemas/`, and the page in `ui/`.

## 4. Data

### Tables

| Table | One row is | Rules the database enforces |
| --- | --- | --- |
| `repo` | A repository Foreman has seen | Unique name; risk is low, normal or high |
| `goal` | A prompt or spec the owner gave | States: specifying, active, testing, done, parked |
| `job` | One issue to build | One job for each issue; ten states |
| `job_dep` | A job that needs another first |  |
| `attempt` | One run of one worker | At most one live attempt for a job or a goal; carries a fence number and a lease |
| `review` | A verdict on one commit | One for each job and commit |
| `policy_rule` | A rule the owner taught | Must name who created it and the text it came from |
| `decision` | A question, and its answer once given |  |
| `provider` | Breaker state and caps for a model provider |  |
| `api_spend` | The cost of one paid call | One for each attempt |
| `event` | Something that happened | Rows are only added |
| `outbox` | A message to send | Unique key, so a repeat cannot queue twice. Slack takes no key, so a send whose reply is lost goes again |
| `meta` | Small values such as the current phase |  |

### Files

Everything else sits in Foreman's state folder: settings, the inbox and its replies, one folder for each attempt with its prompt and log, repository mirrors, checkouts, a snapshot for the page, and database backups. `FOREMAN_HOME` moves the whole folder.

Finished checkouts are deleted. Old events, attempt folders and mirrors are kept, and nothing prunes them. Proposed: delete attempt folders after 90 days, once the owner confirms the period.

## 5. How a job moves

```mermaid
stateDiagram-v2
  [*] --> ready
  ready --> building
  building --> verifying
  verifying --> reviewing: commands and CI pass
  verifying --> fixing: a check fails
  reviewing --> merging: verdict is pass, or documentation only
  reviewing --> fixing: findings
  fixing --> verifying
  merging --> verifying: the default branch moved
  merging --> done
```

The diagram shows the usual path. A job can also go to `waiting` (it has a time to wake, and one behind a parked job wakes as soon as that job moves), `needs_decision` (it has an open question) or `parked` (it needs the owner). `store.MOVES` lists every allowed move, and any other move raises `BadMove`.

1. Sync finds an issue from the owner or a trusted opener. If it has no acceptance commands, a triage worker reads the code and writes them.
2. A builder works in its own checkout. When it finishes, Foreman takes the files out, scans them for secrets, commits and pushes them itself, and opens a pull request.
3. Foreman runs the acceptance commands in a sandbox and waits for CI.
4. One reviewer reads the change. Later rounds see the new changes and the earlier findings.
5. Foreman merges, asks, or sends the job back. After a merge it watches the default branch for 2 hours, and it watches for a revert for 14 days.

### The loop

`Engine.tick` runs these steps in order: `after_gap`, `commands`, `apply_pending`, `sync`, `watch_attempts`, `wake`, `advance`, `limits`, `start_work`. Sending messages, the daily summary, the rollout check and the hourly backup follow. A failed step records an event and the next step still runs. The loop pauses for about 5 seconds between rounds, or less when a command arrives.

### Limits

These are defaults from `config.py`. The settings file can change them.

| Limit | Value |
| --- | --- |
| Time in a state | ready 4 h, building 2 h, verifying 90 min, reviewing 60 min, fixing 2 h, merging 90 min |
| Time for one worker | builder 90 min; planner and tester 60 min; test commands 45 min; reviewer and triage 20 min; decider and doctor 15 min; canary 5 min |
| No first event, or silence | 90 seconds, or 10 minutes |
| Memory for one worker and its children | 6,144 MB, sampled about every 10 seconds |
| Token spike | New builds pause for the UTC day at three times the last 7 days' average, once the day has used 50 million |
| Tokens for one worker | builder 12 million; planner and tester 6 million; reviewer and triage 1.5 million; a second review 600,000; decider and doctor 800,000; canary 200,000 |
| Workers at once | 4 in all, 2 for each repository, 2 test runs; Claude 4, Codex 2, OpenAI 2 |
| Tokens for a UTC day | Claude 400 million, Codex 60 million, OpenAI 20 million |
| OpenAI spend | 130 dollars for each period, which starts on the 13th |
| Fix rounds | 2, then one fresh builder |
| Questions one job puts to the owner in a day | 3, then the job stops and says so once. Merge and revert questions are always asked. Fixed in `engine.py` |

## 6. Workers and providers

| Provider | Default model | Used for |
| --- | --- | --- |
| Claude | `claude-sonnet-5-6`; `claude-opus-5-6` for planning, deciding, testing and high risk builds | All roles |
| Codex | `gpt-5.6-sol` | All roles; the second choice for most work, and the usual reviewer of what Claude built |
| OpenAI API | `gpt-6.3-astra` | Reviews and its own canary. Off by default |

Workers start without the owner's personal settings, plugins or helper agents. Each run receives one prompt and returns JSON that matches a schema. Reviewer, decider, doctor, triage and planner cannot write files.

The OpenAI reviewer is different: it has no tools. It receives the issue text, the diff, and the full text of changed files up to 600,000 characters, with `store` set to false. Foreman reserves the worst cost before each call and replaces it with the real cost afterwards. The review says what the model could not see.

Code sorts each failure into a class. A usage limit or sign-in failure opens that provider's breaker, and the work moves to another provider. Other provider errors wait 1, 5 and then 15 minutes. When a breaker may close, a canary run tests the provider first. A job that keeps failing gets a doctor run at most twice, and is then parked with the reason.

## 7. Security and trust

Issue text, repository files and model output are data. Only the owner's own channels can answer a question, create a rule or start a goal, with one exception: an issue labeled `build:goal` from a trusted opener.

| Risk | What the code does | What remains |
| --- | --- | --- |
| A worker reads private files or tokens | The sandbox hides the home folder except the checkout and toolchains. Test commands can also read its `package.json` and the packages in its `node_modules`, where Node looks. Workers get no GitHub or OpenAI credentials | Workers run as the owner's macOS user. The separate user in the design is not built (INV-4, question 1) |
| A worker leaks code | Network access from a worker is limited to its model provider and package registries. Test commands get localhost only, after an online install step. That step runs no npm install scripts and builds no Python package | A worker could send the one repository it holds to a package registry |
| Hostile hooks or git settings in a checkout | Git with a token runs only in Foreman's own mirror (INV-9) |  |
| A secret in a change | Known formats are blocked before a push, a post or an OpenAI call (INV-7) | A secret in an unknown format gets through |
| Instructions planted in an issue | Text is fenced and labeled as data. Risk comes from paths, and a worker can only raise it | The model may still be misled. Tests, review and path rules are the defense |
| Someone else opens the page | Localhost only, a one-time code, a cookie, and a token with a same-origin check for each command | Any program running as the owner can write to the inbox and give Foreman orders |
| A merge deploys to production | Deploy scripts, workflows and Terraform files count as high risk | Foreman does not know which default branches deploy on merge (INV-10) |

The last row applies to repositories whose hosting service deploys each push to the default branch. Proposed: let the owner mark such a repository `risk: high` in the settings today, and add a per-repository `deploys` flag that raises `production_deploy` for every merge.

### Rules

`policy.py` has 16 categories. Twelve ask the owner by default, and four of those are guarded: production deploys, data deletion, secrets and sign-in, and spending. When rules overlap, the narrowest wins, and asking wins a tie. If a rule is taught from a question whose category does not show in the changed paths, it covers those paths only.

## 8. Failure handling

| Failure | Response | Covered by |
| --- | --- | --- |
| Foreman stops midway through a push, pull request or merge | On restart it looks for the result on GitHub before it tries again | faults class `Restarts` |
| A worker vanishes, hangs or never starts | It is stopped, recorded and retried within limits | faults, FR-13 and FR-14 |
| A late result from a replaced worker | The fence number no longer matches, so it is refused | INV-8 |
| GitHub is down or limits requests | The loop records it and waits until the time GitHub gives | `engine.gh_error` |
| The Mac sleeps | Live work gets the lost time back before any limit is checked | `engine.after_gap` |
| The disk is full or the database is locked | No new work starts, and a full disk raises an alert | NFR-6 |
| Slack is down | A Mac window shows the question instead | FR-50 |
| The daemon stops | The watcher restarts it, at most three times in 30 minutes | FR-62 |
| The Mac is off | AWS sends an email after 10 minutes, once the module is applied | FR-63, not live |

## 9. Interfaces

### Command line

The parser in `cli.py` defines `status`, `questions`, `rules`, `goal`, `stop-goal`, `answer`, `teach`, `rule`, `pause`, `resume`, `enable`, `disable`, `retry`, `park`, `rollout`, `canary`, `own`, `rebuild`, `replay` and `open`, plus `daemon`, `web` and `watch` for the services. The [README](../../README.md) shows how to use them. A command that changes something writes one JSON file to the inbox and waits for the reply.

`replay` reads the database and the local mirrors, starts only triage and reviewer workers, and writes only under `replay/` in the Foreman home folder. It runs from the terminal only, and starts nothing without `--yes`.

### Page

| Route | Purpose |
| --- | --- |
| `POST /api/login` | Trades a one-time code (valid 5 minutes) for a session cookie (90 days) |
| `GET /api/state` | Everything the views need |
| `GET /api/job/<id>`, `GET /api/log/<id>` | One job, or one log, with secrets masked |
| `GET /api/events` | A live stream, for at most 8 pages |
| `GET /api/token` | The token each command must carry |
| `POST /api/command` | Puts a command in the inbox |

### Settings

`config.json` in the state folder overrides `config.DEFAULTS`. For one repository, `repos.<name>` accepts `risk`, `protected`, `checks`, `setup` and `max_active`.

## 10. Rollout and operations

### Phases

| Phase | What runs | Gate to the next |
| --- | --- | --- |
| 1 | Watching only | 72 hours, no unexplained stall in the last 3 days, at least 24 hourly comparisons with GitHub and all matching |
| 2 | One repository | 20 merged jobs and the quality checks |
| 3 | Goals and three repositories | A goal from a short prompt, a goal from a full spec, one failover, and the quality checks |
| 4 | All repositories | Every repository on, 14 days, 90th percentile from pull request to merge under 4 hours, and the quality checks |
| 5 | Ready for the Mac Studio | No gate in code |

The quality checks ask for 99% of workers confirmed within 90 seconds, a median review under 800,000 tokens, no duplicate pull request and no merge that broke a default branch. `rollout.py` would add five repositories a day in phase 4. The owner switched all of them on instead. The phase 4 result was not read for this document.

### Move to the Mac Studio (phase 5, not built)

This starts after the end of February 2027. The design's steps are Decided; the order around the owner marker is Proposed.

1. Done: the owner marker (FR-66). A second Mac watches while the first one works.
2. Set up the new Mac, restore the database there, and run in watching mode for 48 hours.
3. Stop the services on the old Mac, copy its database over, and run `foreman own` on the new Mac with 4 workers. Go to 8 after two clean days.
4. Keep the old Mac as a standby. Its services may run, because it only watches and sends no heartbeat.

The gate is 7 days on the new Mac, one pulled plug with a remote unlock and full recovery, one rehearsed restore onto the old Mac, and one received heartbeat alarm.

### Backup and restore

`daemon.backup` copies the database each hour on the same disk. The README has the restore steps. A test covers a copy that was cut short. No test covers the restore or the limits of 24 and 30 copies, and nothing leaves the Mac yet. After a restore, new attempts are numbered above the highest run folder on disk, so they never pick up an old worker's files. `foreman rebuild` covers the case with no backup. It reads each job's checks from a hidden last line in the pull request, and parks a job whose pull request has none.

### AWS

`deploy/aws` defines a versioned bucket, an alarm, an email subscription and a policy that can write but cannot read. It has not been validated or applied. Only the owner applies it. It has no budget alert.

## 11. Tests

The suite uses `unittest`, with fake models and a fake GitHub, a real SQLite database and real git repositories in temporary folders.

| File | Covers |
| --- | --- |
| `tests/test_flow.py` | Whole paths from issue or goal to merge |
| `tests/test_faults.py` | Crashes, lost replies, provider failures, hostile input, and random faults |
| `tests/test_units.py` | Rules, limits, rollout gates, the watcher and the installer |
| `tests/test_openai.py` | Reviews through the API and the dollar cap |
| `tests/test_web.py` | Sign-in, commands and page data |
| `tests/test_safety.py` | The memory limit, the token spike, the owner marker and the rebuild |
| `tests/test_watcher.py` | More of the watcher, the daily summary, the backup, and places where Foreman could go quiet |
| `tests/test_sandbox.py` | Sandbox settings and, where the system allows it, real escapes |

CI runs the suite on macOS 15 and Ubuntu 24.04 for each pull request and each push to `main`. Both jobs passed on `c13d8a4`.

The full suite ran on 24 December 2026 in a fresh clone on a Mac: 268 tests passed in 340 seconds, with none skipped. The macOS sandbox tests were among them. The suite needs to open a local port, so it fails inside a shell that forbids that.

What has no test: the views in a real browser, the restore and the number of backups kept, worker limits, the daily cap thresholds and reminders. No automated test calls a live model or GitHub.

## 12. Work to do

### In progress

A change to `engine.py`, `github.py`, `verify_run.py` and `workers.py` is being made in another checkout (FR-29). It handles CI runs that GitHub cancels for lack of a runner. At this commit `engine.check_ci` treats a cancelled run like a failed one. It asks the builder for a fix unless the default branch fails the same checks. The result of that work is not described here. Update this section when it merges.

### Next, in this order (Proposed)

| Step | Change | Done when | Requirement |
| --- | --- | --- | --- |
| 1 | Record the merge commit in `engine.dependency_pr`, and have `watch_main` read it | A test with a fake GitHub breaks the default branch after a Dependabot merge, and the repository pauses with a question | FR-42 |
| 2 | Read every page of repositories and pull requests in `github.py` | A test with 71 repositories and 31 pull requests sees all of them | FR-4 |
| 3 | Test `daemon.backup` and a restore | A test restores a copy and finds the same jobs | FR-64 |
| 4 | Test the worker limits and the 80% and 100% daily caps | Four tests fail when the matching check is removed | FR-15, FR-21 |
| 6 | Encrypt and upload backups | A test decrypts an uploaded copy from a fake `aws` command. Needs answers to questions 3 and 4 | FR-65 |

Splitting `engine.py` waits for question 7 and for the work in progress to merge.

## 13. Where the code differs from the design

- The design asked for a private repository. This one is public.
- Workers run in sandboxes under the owner's user, with no separate user.
- After a broken merge Foreman offers a revert as a question. The design had it open the revert by itself.
- Slack questions are answered by text through OpenClaw, with no buttons.
- Time limits are longer than designed. Building has 2 hours (90 minutes in the design), and reviewing has 60 minutes (20 in the design).
- The OpenAI reviewer, its dollar cap, and the handling of Dependabot updates were added later.
- The scout, repository creation and offered rules are not built.
- The replay suite (`foreman replay`) stands triage in for planning and does not replay OpenAI API reviews.

## 14. Commands in these documents

"Ran" means it was run on 24 December 2026 in a fresh clone. "Read" means it was read in the repository and not run.

| Command | Source | Marked |
| --- | --- | --- |
| `python3 -m unittest` | README, CI | Ran |
| `python3 -m foreman.cli --help` | `foreman/cli.py` | Ran |
| `python3 -m foreman.cli teach --help` | `foreman/cli.py` | Ran |
| `wc -l foreman/*.py` | For the module sizes | Ran |
| `sh deploy/install.sh` | README | Read |
| `foreman` subcommands in section 9 | README, `foreman/cli.py` | Read |

## 15. Owner decisions

The questions and their decisions are in [section 13 of the requirements](../prd/PRD-v1.md#13-questions-answered-by-the-owner), so there is one list. Questions 1, 3, 4 and 7 affect the build order above.

## 16. Approval

Not yet approved. Approve the requirements first, since this document depends on them.
