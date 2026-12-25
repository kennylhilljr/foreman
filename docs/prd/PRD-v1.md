---
title: "Foreman product requirements"
type: prd
version: 1
status: draft
owner: "kennylhilljr"
artifact_type: product-specification
date: 2026-12-24
---

# Foreman product requirements (v1)

Status: Draft, awaiting the owner's approval.

This document says what Foreman is for and what it must do. It brings the approved design of 22 December 2026 into the repository and updates it to the code at commit `c13d8a4`. The [specification](../spec/SPEC-v1.md) covers how it works.

It follows the owner's spec-driven development standard, version 3, scaled to one person. Left out as empty here: component PRDs, the scope map, decision owner tags, several approvers, service levels, data residency and support rotas.

## How to read the tables

Each requirement keeps its id for good. P1 must work for Foreman to be worth running, P2 should, and P3 could.

- Basis is Decided when the owner settled it in the design or since, and Proposed when it was inferred from the code or from a gap. A Proposed item is not a decision until the owner accepts it, even if it is already built.
- Status was checked by reading the code and its tests. "Built and tested" means an automated test covers the main behavior, and the evidence says where part of a requirement has no test. Most tests use fake models and a fake GitHub.
- Evidence names a test by its file, so flow is `tests/test_flow.py`, and faults, units, openai, web and sandbox follow the same pattern. Other files are in `foreman/` unless a path is given.

## 1. Problem

The owner runs many repositories alone and uses Claude and Codex to write most of the code. The setup before Foreman did ship work, but it failed in ways nobody saw. Handing out work meant sending a chat message to one AI session, with no proof that anything started. Watchdogs logged success without checking. Questions for the owner went undelivered. Reviews used about 3 million tokens each, largely because every review loaded a full personal setup and started helper agents.

Foreman replaces the part that hands out, checks and merges work with ordinary code. Models still plan, build and review. They no longer run the queue.

## 2. Who it is for

There is one user, the owner. They want to give an instruction, answer the few questions that need them, and find finished work merged. No other user is planned.

## 3. Scope

Foreman takes goals and issues, plans and builds them with model workers, runs the checks, gets a review, merges what the rules allow, and asks about the rest. It also watches its own health and reports to the owner.

### Non-goals

- Serving more than one owner, or pooling model accounts.
- Replacing GitHub, chat in OpenClaw, or the Claude and Codex command line tools.
- Deploying to production without an answered question.
- Applying Terraform. The owner does that.
- Running models at home, or running workers on more than one computer at a time.
- Hosting on a cloud server. AWS holds a heartbeat alarm and backups only.
- A workflow engine such as Temporal. One host does not need it.
- Building issues from people the owner has not listed.

## 4. Outcomes

The baselines come from the owner's logs, read on 22 December 2026 for the design. Current values live in Foreman's own database, which was not read for this document. The design sets no dates, so each target is due when the phase named here ends.

| ID | Measure | Before Foreman | Target | Checked by |
| --- | --- | --- | --- | --- |
| OUT-1 | Median tokens per review | About 3.0 million (mean) | Under 800,000 | Gates of phases 2 to 4 |
| OUT-2 | Workers confirmed by an event within 90 seconds | Not measured | 99% | Gates of phases 2 to 4 |
| OUT-3 | Time from open pull request to merge, 90th percentile | 32 hours | Under 4 hours | Gate of phase 4 |
| OUT-4 | Jobs past their time limit with no alert | Common | 0 | Watcher, each minute; not part of a gate |
| OUT-5 | Questions delivered and acknowledged | Five were waiting unseen | 100% | Not measured by any gate |
| OUT-6 | Jobs that need the owner | Not measured | Under 5% | Not measured by any gate |

## 5. What must never happen

Each of these is P1. INV-4 and INV-10 come with limits that section 7 of the specification explains.

| ID | Foreman must never | Source | Status | Evidence |
| --- | --- | --- | --- | --- |
| INV-1 | Push to a default branch, force push, or push to a branch outside `foreman/`. | `AGENTS.md` | Built and tested | units `test_only_foreman_branches_are_pushed`; faults `test_only_foreman_branches_appear` |
| INV-2 | Merge a job when an acceptance command, CI or its required review has not passed. A repository without CI counts as having nothing to pass. | `AGENTS.md` | Built and tested | faults `test_cancelled_ci_on_a_pull_request_does_not_count_as_passed`; flow `test_stops_after_two_rounds_and_one_fresh_builder` |
| INV-3 | Give a worker a GitHub token, a cloud credential or Keychain access. The OpenAI review process alone reads its own key, and it runs no tools and no repository code. | `AGENTS.md` | Built and tested | flow `test_workers_get_no_tokens`; sandbox `test_git_gets_the_token_but_no_environment_does`; openai `test_a_review_from_start_to_merge` |
| INV-4 | Let a worker or test command read the rest of the home folder or write outside its own checkout, temporary folders and cache. | Design | Partly built | The settings are tested, and sandbox `test_escapes` runs the macOS sandbox for test commands where it can. The separate low-privilege macOS user in the design is not built |
| INV-5 | Create or change a rule because of text in an issue, pull request or repository. | Design | Built and tested | faults `test_an_issue_cannot_create_a_rule` |
| INV-6 | Let a worker lower the risk of its own change. | `AGENTS.md` | Built and tested | units `test_a_worker_label_cannot_lower_the_risk`; faults `test_a_claimed_risk_outlasts_a_fix_round` |
| INV-7 | Push, post or send to OpenAI text that matches a known secret pattern. | Design | Built and tested | faults `test_a_secret_is_never_pushed`; units `test_a_secret_is_never_sent`; openai `test_a_secret_is_never_sent` |
| INV-8 | Accept a result from a finished or replaced attempt. | `AGENTS.md` | Built and tested | faults `test_a_result_from_a_replaced_worker_is_refused` |
| INV-9 | Run git inside a worker's own `.git` folder with hooks or settings the worker left there. | `AGENTS.md` | Built and tested | faults `test_planted_hooks_and_config_never_run` |
| INV-10 | Deploy to production without an answered question, or apply Terraform. | Design | Built but untested | Foreman holds no deploy or Terraform code. Changes to deploy scripts and Terraform files are high risk in `policy.PATHS`, but no test covers a deploy started by a merge |

## 6. Decisions already made

The owner made these in the design or since. They are Decided.

- Claude stays on the owner's subscription, with a daily token cap and at most 4 Claude workers at once.
- Low and normal risk changes merge without asking. High risk changes wait for an answer or a taught rule.
- The owner can teach Foreman to decide a kind of question, for one repository or all.
- GPT-6.3 Astra reviews changes through the OpenAI API, paid from API credits. It was added after the design and is off until the settings turn it on.
- All repositories are switched on. The owner did this in phase 4, in place of the slower rollout of five a day.
- The permanent home is a Mac Studio. That move is phase 5 and comes after the end of February 2027.
- AWS provides a heartbeat alarm and offsite backups, with no server.
- Foreman runs one full review for each change, and later rounds see only what is new.

## 7. Functional requirements

### Goals and issues

| ID | Requirement, stated as its acceptance criterion | Priority | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FR-1 | When the owner gives a prompt or a spec through the command line, the web page or an issue labeled `build:goal`, Foreman shall save it as a goal for that repository. | P1 | Decided | Built and tested | flow `test_short_prompt_to_finished_goal`; units `test_a_goal_issue_is_claimed_once_its_repository_is_on` |
| FR-2 | When the owner or a trusted opener files an issue in an enabled repository, Foreman shall make one job for it, and shall make none for an issue by anyone else. | P1 | Decided | Built and tested | flow `test_issue_to_merge`, `test_untrusted_issue_is_ignored` |
| FR-3 | If an issue carries `bot:stop`, `bot:no-code`, `question` or `wontfix`, then Foreman shall not build it, and shall park a job already under way. | P1 | Proposed | Built and tested | units `test_owner_only_issues_are_never_built`, `test_a_label_added_later_stops_the_job` (these use `bot:no-code` and `bot:stop`) |
| FR-4 | Foreman shall read every repository of the owner that is not a fork, archived or on the skip list, with all its open issues and pull requests. | P1 | Decided | Partly built | `github.py` `QUERY` stops at 70 repositories and 30 open pull requests each, with no warning. Issues are complete: units `test_every_open_issue_is_read` |
| FR-5 | When a goal starts, the planner shall return issues that each have files, dependencies, a risk and at least one acceptance command. If a plan breaks these rules, then Foreman shall reject it and file nothing. | P1 | Decided | Built and tested | units `test_a_plan_that_is_rejected_is_not_announced` covers a dependency loop; the other checks in `goals.check_plan` have no test of their own |
| FR-6 | When a plan is accepted, Foreman shall file each planned issue once, even if it restarts midway or loses the reply from GitHub. | P1 | Decided | Built and tested | flow `test_crash_while_filing_issues_files_each_once`; units `test_a_planned_issue_is_filed_once_when_the_reply_is_lost` |
| FR-7 | When a plan is accepted, Foreman shall send the owner its summary with the command that stops the goal. When the owner stops a goal, its unfinished jobs shall be parked. | P1 | Decided | Built and tested | units `test_a_plan_that_is_rejected_is_not_announced`; flow `test_stop_goal`; faults `test_stopping_a_goal_stops_its_planner` |
| FR-8 | When every job of a goal is done, an acceptance tester shall compare the product with the original request, and each gap shall become a new issue, for at most three rounds. | P1 | Decided | Built and tested | flow `test_gaps_found_by_the_tester_become_work`; the three round stop in `goals.result` has no test |
| FR-9 | Where the product is a web app, the acceptance tester shall use it in a browser. | P2 | Decided | Not built | `workers.claude_cmd` gives the tester file tools and a shell only |
| FR-10 | When a repository has no ready work, a weekly scout shall propose issues for it. | P3 | Decided | Not built | No such role in `prompts/` or `workers.schema` |
| FR-11 | Where a goal is for a new product, the planner may have a private repository created for it. | P3 | Decided | Not built | `github.py` has no call that creates a repository |
| FR-12 | When every parked job of a parked goal has later finished, Foreman shall resume the goal and run its final check. | P2 | Proposed | Built and tested | `goals.revive`; flow `test_a_parked_goal_resumes_when_its_parked_job_is_retried`, `test_a_goal_the_owner_stopped_stays_stopped` |

### Running the work

| ID | Requirement, stated as its acceptance criterion | Priority | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FR-13 | If a worker emits no event within 90 seconds, then Foreman shall stop it, try once more, and then treat the job as failed. | P1 | Decided | Built and tested | faults `test_a_worker_that_never_starts` |
| FR-14 | If a worker is silent for 10 minutes, passes its time limit or passes its token cap, then Foreman shall stop it and record why. Codex reports tokens only when a run ends, so the token cap stops only Claude workers; a killed Codex run is charged an estimate. | P1 | Decided | Built and tested | faults `test_a_silent_worker`, `test_past_its_lease`, `test_over_the_token_cap` |
| FR-15 | While 4 model workers run, or 2 jobs are active in one repository, Foreman shall start no more there. Both limits shall come from the settings. | P1 | Decided | Built but untested | `engine.try_start` and `engine.blocked`; no test sets or reaches either limit |
| FR-16 | While a job is changing a file, Foreman shall not start another job in that repository that names the same path. | P1 | Decided | Built and tested | flow `test_two_jobs_never_touch_one_file_together`. Only identical entries match; a glob does not match a path inside it |
| FR-17 | While the load is above 1.5 times the core count or available memory is under 3,000 MB, Foreman shall start no new work. | P2 | Decided | Built but untested | `engine.host_busy`; `tests/harness.py` switches both checks off |
| FR-18 | If a worker and its children pass 6 GB of memory, then Foreman shall stop that worker. | P2 | Decided | Built and tested | `engine.too_big`; safety class `Memory` |
| FR-19 | When Foreman restarts, it shall find workers that still run, retry those that vanished, and repeat no push, pull request or merge. | P1 | Decided | Built and tested | faults class `Restarts` (9 tests on restarts and lost replies) and `test_random_faults` |
| FR-20 | If a provider reports a usage limit or a sign-in failure, then Foreman shall stop using it and give the work to the other one. If both are out, then jobs shall wait with a wake time. | P1 | Decided | Built and tested | faults `test_quota_moves_the_work_and_does_not_charge_the_job`, `test_sign_in_failure`, `test_both_out_waits_with_a_time_then_a_canary_reopens` |
| FR-21 | While a provider is over 80% of its daily token cap, only reviews, decisions, diagnoses and fixes shall start on it. At 100% nothing shall start on it until the next UTC day. | P2 | Decided | Built but untested | `budgets.available`; no test reaches either threshold for Claude or Codex |
| FR-22 | If a day's token use reaches three times the average of the last 7 days, then Foreman shall pause new builds and alert the owner. | P2 | Decided | Built and tested | `budgets.spike`; safety class `Spike`. It needs a week of history and at least 50 million tokens that day |
| FR-23 | If a change still fails after two fix rounds, then one fresh builder on the other provider shall try, and after that the job shall be parked. | P1 | Decided | Built and tested | flow `test_stops_after_two_rounds_and_one_fresh_builder` |
| FR-24 | If a job passes its time limit, then Foreman shall record it, and shall diagnose or park work stuck in checks or merging. | P1 | Decided | Built and tested | faults `test_ci_that_never_ends_parks_the_job`; units `test_a_late_job_nobody_reported_is_seen` |
| FR-25 | Where a provider is set to `api` sign-in, Foreman shall run it on an API key with a dollar cap. | P2 | Decided | Partly built | Works for OpenAI reviews only. For Claude and Codex `auth_mode` is stored and shown, and nothing acts on it |

### Checks and review

| ID | Requirement, stated as its acceptance criterion | Priority | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FR-26 | Foreman shall run the acceptance commands itself, and shall not merge a job that has no command or a failing one. | P1 | Decided | Built and tested | flow `test_failed_acceptance_goes_back_to_the_same_session`; faults `test_nothing_to_verify_with_does_not_pass` |
| FR-27 | When a fix or feature comes with a new test, Foreman shall confirm that the test fails without the change. | P2 | Decided | Partly built | `prompts/builder.md` and `prompts/triage.md` ask for it; the controller never checks |
| FR-28 | If CI fails on a pull request, then its log shall go to the builder, unless the default branch fails the same checks, in which case the job shall wait. | P1 | Decided | Built and tested | flow `test_ci_failure_is_fixed`, `test_same_failure_on_main_waits` |
| FR-29 | If GitHub cancels a CI run for lack of a runner, then Foreman shall neither count it as a pass nor send the job to a builder as a code failure. | P1 | Proposed | Partly built | In progress in another checkout. Here a cancelled run never passes (faults `test_cancelled_ci_on_a_pull_request_does_not_count_as_passed`), but `engine.check_ci` still asks for a fix |
| FR-30 | When tests and CI pass, one review shall run for the commit, by GPT-6.3 Astra if it is available and otherwise by the model that did not build it. If only the builder's own model is free, then the posted review shall say so. | P1 | Decided | Built and tested | openai `test_a_review_from_start_to_merge`; the wording for a stand-in review has no positive test |
| FR-31 | When a reviewed change is revised, the next review shall cover only what changed and the earlier findings. If only the default branch moved, then the review shall stand. | P1 | Decided | Built and tested | flow `test_review_findings_are_fixed_then_only_the_delta_is_reviewed`, `test_default_branch_moves` |
| FR-32 | If a review finds a P0, P1 or P2 problem, then the builder shall fix it or dispute it, and the reviewer shall decide a dispute. | P1 | Proposed | Built and tested | faults `test_a_disputed_finding_goes_back_to_the_reviewer` |
| FR-33 | Where a change touches documentation only, Foreman shall skip the model review. Where it touches only a dependency lock file, it shall also skip it. | P2 | Decided | Partly built | flow `test_docs_skip_the_review`, units `test_only_documentation_skips_review`. A job that changes only a lock file is still reviewed |
| FR-34 | Where a change touches a protected path, the review shall run at high effort. | P2 | Decided | Partly built | `workers.codex_cmd` does this for Codex. Claude and OpenAI reviews always run at medium |
| FR-35 | The OpenAI provider shall take reviews and its own canary only. If it gives no verdict, then Claude or Codex shall review the commit at once. | P1 | Decided | Built and tested | openai `test_reviews_only`, `test_refusal`, `test_out_of_credit_stops_until_the_next_period` |
| FR-36 | Before each OpenAI call, Foreman shall reserve its worst cost, and shall skip the call if the total for the billing period could pass the cap (130 dollars by default). | P1 | Proposed | Built and tested | openai `test_the_worst_case_is_a_bound`, `test_at_the_cap_the_others_review`, `test_a_killed_call_counts_at_its_worst` |

### Merging

| ID | Requirement, stated as its acceptance criterion | Priority | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FR-37 | When acceptance commands, CI and review pass on a low or normal risk change, Foreman shall merge it without asking. | P1 | Decided | Built and tested | flow `test_issue_to_merge` |
| FR-38 | Where a change is high risk by its paths, the plan, the repository or a worker's claim, Foreman shall ask before merging unless a taught rule covers every risky category. | P1 | Decided | Built and tested | faults `test_a_high_risk_repository_asks_before_merging`, `test_high_risk_from_the_plan_alone_goes_to_the_owner`, `test_one_rule_does_not_cover_two_risky_categories` |
| FR-39 | When the default branch has moved, Foreman shall bring it in with a merge commit and check again, and shall give conflicts to the builder. | P1 | Decided | Built and tested | flow `test_default_branch_moves`, `test_conflict_goes_to_the_builder`, `test_a_merge_that_drops_mains_changes_is_not_accepted` |
| FR-40 | If a job's merge breaks the default branch, then Foreman shall pause that repository and offer a revert. | P1 | Decided | Built and tested | faults `test_a_merge_that_breaks_main_pauses_and_the_revert_merges` |
| FR-41 | When a minor or patch Dependabot update has passing CI, Foreman shall merge it without a model review, and shall ask about a major or workflow update. | P2 | Proposed | Built and tested | faults `test_a_minor_update_merges_after_a_failed_try`, `test_a_major_update_asks`, `test_a_workflow_update_only_asks` |
| FR-42 | When Foreman merges a Dependabot update, it shall watch the default branch in the same way as after a job. | P1 | Proposed | Not built | `engine.dependency_pr` records no commit to watch, and `engine.watch_main` reads jobs only |
| FR-43 | Where a change touches a GitHub workflow file, Foreman shall have the builder take that file out and shall push the rest itself. It shall never ask the owner to push. | P2 | Decided | Built and tested | faults `test_a_workflow_file_is_taken_out_without_asking`, `test_a_builder_that_only_claims_a_workflow_change_is_still_pushed` |
| FR-44 | Where `co_author` is set, each merged job shall credit that person as co-author. | P3 | Proposed | Built and tested | flow `test_the_owner_is_co_author_of_a_merged_change` |

### Questions, rules and messages

| ID | Requirement, stated as its acceptance criterion | Priority | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FR-45 | When a worker asks a question, code shall send it to the decider or the owner by its category, with two to four options. After four decided questions on one job, the next shall go to the owner. | P1 | Decided | Built and tested | faults `test_a_model_that_keeps_asking_reaches_the_owner`, `test_a_risky_change_asks_and_next_time_is_decided` |
| FR-46 | When the owner answers with "decide yourself next time", Foreman shall save a rule for that repository or all of them, state it in one sentence and say how to undo it. | P1 | Decided | Built and tested | web `test_answer_with_next_time_makes_a_rule`, `test_the_rule_is_shown_before_it_is_saved` |
| FR-47 | Where a rule would let Foreman decide production deploys, data deletion, secrets or sign-in, or spending over a cap, it shall need a second confirmation and cover one repository. | P1 | Decided | Built and tested | faults `test_guarded_categories_need_confirmation`; web `test_a_guarded_rule_asks_for_confirmation_first` |
| FR-48 | If a merge made under a rule breaks the default branch or is reverted, then Foreman shall suspend the rule and tell the owner. | P1 | Decided | Built and tested | faults `test_a_merge_that_breaks_main_pauses_and_the_revert_merges`, `test_a_revert_by_hand_suspends_the_rule` |
| FR-49 | When three similar questions have been answered with the recommended option, Foreman shall offer a rule. | P3 | Decided | Not built | Nothing counts similar answers |
| FR-50 | Foreman shall show each question in a Mac window and send it to Slack when that is set, and shall retry until a channel confirms delivery. | P1 | Decided | Built and tested | faults `test_slack_down_falls_back_to_a_popup`; units `test_without_slack_a_mac_notification_is_delivery` |
| FR-51 | While a question is unanswered, Foreman shall remind the owner after 4 hours and then daily. | P2 | Decided | Built but untested | `engine.limits` |
| FR-52 | When the owner answers, teaches, pauses, starts a goal or asks for status in Slack, OpenClaw shall pass it to Foreman, which shall accept it only for a listed owner id. | P2 | Decided | Partly built | The `--slack-user` option and `inbox.is_owner` exist without a test; the chat tools are not in this repository |
| FR-53 | For each 17:00 local time, Foreman shall send one summary of merges, parked jobs, decisions made alone and token use since the last one, at its next run if it was not running then, unless nothing happened. | P2 | Decided | Built and tested | `outbox.daily`; watcher tests `test_a_missed_summary_is_sent_at_the_next_run` and `test_a_summary_covers_everything_since_the_last_one` |

### Web page and command line

| ID | Requirement, stated as its acceptance criterion | Priority | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FR-54 | The web page shall show running, waiting and stuck jobs, repositories, goals, questions, rules, usage and health, and shall offer the actions that go with them. | P1 | Decided | Built but untested | The data behind it is tested (web `test_page_and_state`); no test draws a view in a browser |
| FR-55 | The page shall listen on localhost only, and shall serve data or accept a command only after sign-in with a one-time code. | P1 | Decided | Built and tested | web `test_nothing_is_served_without_signing_in`, `test_a_code_signs_in_once`, `test_writes_need_the_token_and_this_origin`, `test_tailscale_needs_the_cookie_and_the_login` |
| FR-56 | If the page data, the main loop or the GitHub data is stale, then the page shall say so in a banner. | P2 | Decided | Built but untested | `ui/app.js` `banner` |
| FR-57 | The page shall work at 390 px wide, by keyboard and in light and dark modes, and shall never show a status by color alone. | P2 | Decided | Built but untested | `ui/app.css` has the media queries; no test or recorded check |
| FR-58 | The `foreman` command shall offer every action in the README, and each action shall take effect once. | P1 | Decided | Partly built | Actions are tested through the inbox (faults `test_the_same_command_file_twice_runs_once`); most argument handling in `cli.py` is not. The priority and token cap actions exist on the page only |

### Rollout and operations

| ID | Requirement, stated as its acceptance criterion | Priority | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- |
| FR-59 | Foreman shall start by watching only, and shall enable more repositories only when the checks for the current phase pass or the owner advances it. | P1 | Decided | Built and tested | units `test_phase_1` to `test_phase_4`; flow `test_watching_only_changes_nothing` |
| FR-60 | When the owner disables a repository, it shall stay off until they enable it again. | P1 | Proposed | Built and tested | units `test_an_owners_disable_outlasts_the_rollout` |
| FR-61 | While another bot or person already works on an issue, Foreman shall leave it alone. | P1 | Decided | Built and tested | flow `test_work_owned_by_another_pull_request_is_left_alone`; faults class `Handoff` |
| FR-62 | If the main loop stops or the database is missing, then a separate watcher shall restart the daemon, at most three times in 30 minutes, and alert the owner if that fails. | P1 | Decided | Built and tested | units class `Watcher`; the limit of three restarts has no test |
| FR-63 | While Foreman is healthy, the watcher shall send a heartbeat to AWS each minute, and AWS shall email the owner after 10 minutes without one. | P1 | Decided | Built but untested | `watch.heartbeat`, `deploy/aws/main.tf`. The module has not been validated, per its own README |
| FR-64 | Foreman shall copy its database every hour, and shall keep 24 hourly and 30 daily copies. | P1 | Decided | Built but untested | `daemon.backup`; the copy has a test, `test_a_backup_cut_short_does_not_count_as_the_days_copy`. The restore steps in the README and the limits of 24 and 30 copies have none |
| FR-65 | Foreman shall encrypt each backup and upload it to S3. | P1 | Decided | Partly built | The bucket is defined in `deploy/aws/main.tf`; no code encrypts or uploads |
| FR-66 | When Foreman starts, it shall check an owner marker in GitHub, and shall not run if another Mac holds it. | P1 | Decided | Built and tested | `marker.py`; safety class `Marker`. A Mac without the marker watches and starts nothing. `daemon.lock` still covers one Mac (units `test_two_daemons_cannot_run_together`) |
| FR-67 | If the database is lost, then `foreman rebuild` shall recreate jobs from GitHub. | P2 | Decided | Built and tested | `rebuild.py`; safety class `Rebuild`. Rules, goals and spending come only from a backup |
| FR-68 | Before a default model or prompt changes, a replay suite shall run past issues through planning and review and compare cost and findings. | P2 | Decided | Built and tested | `replay.py`, `foreman replay`: tests in `tests/test_replay.py` with fake models. The owner starts it; nothing makes them before a change. Not run against real models. Triage stands for planning, and OpenAI API reviews are not replayed |
| FR-69 | When the move to the Mac Studio starts, after the end of February 2027, Foreman shall run there in watching mode for 48 hours before it takes over. | P1 | Decided | Not built | The README has manual steps; it does not include the 48 hours |
| FR-70 | When the owner runs `deploy/install.sh`, it shall install and start three services, and shall refuse a Python older than 3.13. | P1 | Proposed | Built and tested | units class `Install` |
| FR-71 | When a job or goal has no live worker, Foreman shall kill any process still running in its folder whose parent has ended. | P2 | Proposed | Built and tested | `engine.leftovers`, every 15 minutes; faults `test_processes_a_finished_job_detached_are_killed`, on a Mac only |

## 8. Non-functional requirements

| ID | Priority | Quality | Target | Basis | Status | Evidence |
| --- | --- | --- | --- | --- | --- | --- |
| NFR-1 | P1 | Dependencies | The Python 3.13 standard library only, with no pip package. | Decided | Built and tested | `.github/workflows/ci.yml` installs nothing and runs the suite |
| NFR-2 | P1 | No model in the control loop | Scheduling, merging, retries and alerts work when every model is down. | Decided | Built and tested | faults `test_both_out_waits_with_a_time_then_a_canary_reopens` |
| NFR-3 | P1 | Fault tolerance | No random fault loses a job, merges it twice, opens a second pull request or leaves it waiting without a reason. | Decided | Built and tested | faults `test_random_faults` |
| NFR-4 | P1 | Offline tests | The suite never touches the network, GitHub, Slack, the Keychain, launchd or the real state folder. | Decided | Built and tested | `tests/harness.py` |
| NFR-5 | P2 | Freshness | A state change shows on an open page within 5 seconds. | Decided | Built but untested | `web.py` checks every 2 seconds; nothing measures the delay |
| NFR-6 | P1 | Full disk or locked database | No new work starts, the loop survives, and a full disk raises an alert. | Decided | Built and tested | units `test_a_full_disk_starts_nothing_and_alerts`, `test_a_locked_database_starts_nothing_and_keeps_the_loop_alive` |
| NFR-7 | P3 | Module size | No module over 600 lines. | Decided | Partly built | `engine.py` has 2,607 lines and `web.py` 632; the rest comply |
| NFR-8 | P2 | Running cost on AWS | Under 2 dollars a month, with a budget alert at 5. | Decided | Not built | Not applied. The module defines no budget alert |

## 9. Status in numbers

| Kind | Built and tested | Built but untested | Partly built | Not built | Total |
| --- | --- | --- | --- | --- | --- |
| Functional | 47 | 9 | 9 | 6 | 71 |
| Must never happen | 8 | 1 | 1 | 0 | 10 |
| Non-functional | 5 | 1 | 1 | 1 | 8 |
| All | 60 | 11 | 11 | 7 | 89 |

The full suite, `python3 -m unittest`, ran on 24 December 2026 in a fresh clone on a Mac: 268 tests passed in 340 seconds and none was skipped. An earlier run in a restricted shell, which did not allow a local port, had 24 errors and 1 failure.

Commands named in this document were read in the code or the README and not run, apart from the test suite. Section 14 of the specification marks each one.

## 10. Gaps that software alone can close

These need no purchase, account or decision from the owner. The first is already under way.

1. Handle CI runs that GitHub cancels for lack of a runner (FR-29). Until it lands, such a run costs a fix round on code that may be fine.
2. Watch the default branch after a Dependabot merge (FR-42).
3. Warn when the 70 repository or 30 pull request limit cuts the list short, then read every page (FR-4). The phase 4 check counts only the repositories it was given, so it would pass with some missing.
4. Test the hourly backup and the restore steps (FR-64).
5. Test the worker limits and the daily cap thresholds (FR-15, FR-21).

## 11. Data

| Data | Where it lives | Sensitivity | Kept for |
| --- | --- | --- | --- |
| Jobs, attempts, decisions, rules and events | SQLite in Foreman's state folder | Private: may quote private issues | No limit; nothing deletes old rows |
| Prompts, model output and test logs | One folder per attempt | Private: holds source code | No limit; nothing deletes them |
| Repository mirrors and checkouts | Foreman's state folder | Private: source code | Mirrors stay; a job's checkout and caches go when the job is done; a test clone goes when its run ends |
| Database backups | The same disk | Same as the database | 24 hourly and 30 daily copies |
| GitHub App key and OpenAI key | macOS Keychain | Secret | Until the owner removes them |
| Review input sent to OpenAI | OpenAI, with `store` set to false | Private: diffs and changed files | Set by OpenAI's own terms |

## 12. Done

Version 1 is done when every P1 requirement is built and tested, the phase 4 checks pass (14 days, with a 90th percentile under 4 hours from pull request to merge), and the owner has answered the questions below. The phase 5 move has its own gate in section 10 of the specification. This definition is Proposed.

## 13. Questions answered by the owner

On 24 December 2026 the owner accepted every recommendation below. Each one is now the decision.

- [x] Q: 1. Should model workers run under a separate low-privilege macOS user before the move to the Mac Studio?
  - Recommendation: Wait for the move. The per-command sandboxes hide the home folder today, and a new user means signing in to each model again. Set the user up as the first step on the new Mac.
- [x] Q: 2. May code from every repository, private ones included, go to OpenAI for review?
  - Recommendation: Add a setting that keeps a named repository away from the API, and list any private repository you would not want sent. Today turning the provider on covers all of them.
- [x] Q: 3. Who holds the key that decrypts offsite backups?
  - Recommendation: Encrypt on the Mac with a public key, and keep the private key somewhere that is neither this Mac nor AWS. Losing the Mac then does not lose the backups.
- [x] Q: 4. Should the AWS heartbeat and bucket go live now, before the move?
  - Recommendation: Yes. The design put them in phase 2. Have an agent validate the module and show you the plan, then apply it yourself.
- [x] Q: 5. Should minor and patch Dependabot updates keep merging with no model review?
  - Recommendation: Yes, once the default branch is watched after those merges too (FR-42). Until then a bad update can break a branch with nobody told.
- [x] Q: 6. Which unbuilt parts of the design do you still want: the scout, new private repositories, offered rules, the usage spike pause, `foreman rebuild` and the replay suite?
  - Recommendation: Keep the usage spike pause and a replay suite of about ten issues. Drop the other four until you miss one.
- [x] Q: 7. Does the 600 line limit for a module still stand?
  - Recommendation: Yes. Split `engine.py` into sync, attempts, merging and questions once the CI cancellation work has landed, with no change in behavior.
- [x] Q: 8. Should this repository stay public? The design called for a private one, and the code names your other repositories and local services.
  - Recommendation: Keep it public, and move those names from the code into `config.json`, which is not in git.

## 14. Approval

Not yet approved. The owner approves this document by changing its status and adding their name and the date. After that, a change goes into version 2.
