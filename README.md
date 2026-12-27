<img src="docs/assets/readme-header.svg" alt="A foreman robot with a checklist stands between a Claude worker and a Codex worker in hard hats. Foreman turns GitHub issues into merged code, with one model building and the other reviewing." width="100%">

# Foreman

Foreman is a controller for autonomous coding on one Mac. It turns GitHub issues and your goals into jobs, starts headless Claude and Codex workers, runs the tests itself, has the other model review the change, and merges low and normal risk work. Anything else becomes a question for you.

No model sits in the control loop. It needs Python 3.13 and nothing from pip, plus `git`, `gh`, `claude`, `codex` and (for Slack messages) `openclaw`.

## Set up

Install the three background services (daemon, web page, watcher) from the checkout. The same script with `remove` stops and uninstalls them.

```sh
cd ~/Documents/GitHub/foreman
sh deploy/install.sh
```

It also puts a `foreman` command in `~/.local/bin`, which needs to be on your `PATH`. If your Python 3.13 is somewhere unusual, set `FOREMAN_PYTHON` to its path. `foreman open` signs you in to the web page.

Settings live in `~/.foreman/config.json` and override the defaults in `foreman/config.py`. Set `slack_channel` to get questions in Slack, and `owner_ids` with your Slack user id and Tailscale login so answers from those places count.

Commands that change something are queued for the daemon. If it is not running, the command says so and runs when the daemon starts. The web page is at http://127.0.0.1:8790.

## Start a goal

Give a short prompt, or a spec file:

```sh
foreman goal ctxd "Add CSV export to the report page"
foreman goal ctxd --file ~/specs/export.md
```

The planner writes issues with acceptance commands, sends you the plan, and starts. A repository Foreman does not run yet keeps the goal until it does. To cancel, use the goal number from the reply:

```sh
foreman stop-goal 1
```

An issue labeled `build:goal` also becomes a goal. Foreman leaves an issue alone if it is labeled `bot:stop`, `bot:no-code`, `question` or `wontfix`.

## Answer a question

```sh
foreman questions
foreman answer 3 1
```

The first number is the question and the second is the option. The option text works too.

## Let other agents ask Foreman

A terminal session or chat agent can get a decision without waiting for you:

```sh
foreman ask "The tests and review passed. Merge pull request 12?" --option "Merge it" --option "Leave it open" --recommend "Merge it" --repo ctxd --asker "a Claude session"
```

Your rules apply as they do to a job's question. Foreman answers what they let it decide, usually within a minute, and the rest comes to you like any other question. Name the kind of question with `--category`; `foreman teach --help` lists them. The exit code is 0 with an answer, 2 when the question went to you, and 3 when there is no answer yet. Running the same command again returns the answer to the same question, so name what it is about, such as the pull request number. Foreman cannot check what the agent says, so an answer holds only if that is true. An answer does not lift a permission check in the agent's own tools.

## Teach a rule, and undo it

Answer and ask not to be asked again, either for that repository or everywhere:

```sh
foreman answer 3 1 --next-time repo
```

You can also write a rule without waiting for a question. `foreman teach --help` lists the categories.

```sh
foreman teach decide dependency --repo ctxd
foreman teach ask dependency
foreman rules
foreman rule remove 2
```

`foreman rule suspended 2` turns a rule off for now and `foreman rule active 2` brings it back. Rules about production deploys, permanent data deletion, secrets or sign-in, and spending over a cap cover one repository and need `--yes`:

```sh
foreman teach decide secrets_auth --repo ctxd --yes
```

A rule is suspended automatically if a merge made under it breaks the default branch.

## Pause

```sh
foreman pause
foreman resume
foreman pause ctxd
foreman resume ctxd
```

`foreman pause` stops new workers, test runs and every merge, Dependabot updates included. Workers that are already running finish. Pausing one repository stops its merges and new jobs there, though jobs already building carry on up to the merge. If a day (UTC) uses three times the tokens of the last week's daily average, Foreman starts no new builds until the next day and tells you; `foreman resume` lets it go on.

To turn Foreman off completely, run `sh deploy/install.sh remove`; nothing is pushed while the daemon is down.

`foreman park 12` stops one job and its worker. `foreman retry 12` runs it again, and `--switch` hands it to the other model. A job that only waits on CI looks at CI again without a builder. CI that GitHub cancels is run again with growing waits, and you are told if it keeps happening.

When a job stops and nobody chose that, Foreman tries it again after 1 hour, then 6 hours, then 24 hours. From the second try on, a fresh builder on the other model looks for a different design. You hear about it once the last try has stopped too. A job you stop with `foreman park` stays stopped.

## See status

```sh
foreman open
foreman status
foreman status --json
foreman rollout
```

`foreman canary claude` tests a provider after a sign-in or usage problem.

## Reviews through the OpenAI API

Foreman can have GPT-6.3 Astra review changes by calling the OpenAI Responses API, paid from API credits. It is off until you turn it on. It only reviews: it never writes code, plans or decides.

Type this command, then copy the key, then press Return. It takes the key from the clipboard, so the key stays out of your shell history. Don't use the version of this command that asks for the key: it keeps only the first 128 characters, and these keys are longer.

```sh
printf 'add-generic-password -U -a foreman -s foreman-openai-api-key -w %s\n' "$(pbpaste)" | security -i
```

Then add this to `~/.foreman/config.json` and run `sh deploy/install.sh` again to restart:

```json
{"providers": {"openai": {"enabled": true}}}
```

To turn it off, set `enabled` to `false` and restart the same way.

For each review OpenAI receives the issue text, the diff, and the full text at the reviewed commit of the changed files, `AGENTS.md` and `CLAUDE.md`, from any repository Foreman runs. Requests set `store` to false. Nothing is sent if the text matches a common key or token format. That check knows only those formats, so keep real secrets out of the repositories.

Spending is capped at `cap_usd` (130) for each period from the 13th to the 13th (`period_day`). Most reviews cost under $1. A call counts at its worst case while it runs, about $4 for a 250,000 byte review and $14 for the largest, and keeps that figure if its cost never comes back. `foreman status` shows the total. The cap counts only Foreman's own calls, so set a limit in your OpenAI account too.

When the API cannot give a verdict (cap reached, no key, errors, refusal, a diff over `max_input_chars`), Claude or Codex reviews that commit as before. After a key, sign-in or credit problem, `foreman canary openai` tries it again.

## Compare a new model or prompt

Before you change a default model or a prompt, run past issues through triage and review again and compare.

```sh
foreman replay
foreman replay --candidate provider=codex,model=gpt-5.6-sol --yes
foreman replay --cases ~/.foreman/replay/STAMP/cases.json --candidate prompts=~/new-prompts --yes
```

Without `--yes` it only lists the cases and how many model runs it would start. These runs spend real tokens from your plan, and they don't count against Foreman's daily caps.

It picks up to 10 merged jobs that a model reviewed, newest first and at most 3 from a repository (`--limit` changes the 10). Each runs under the current config and under every `--candidate`, which takes `provider=`, `model=` (with a provider) and `prompts=`, a folder holding `triage.md` and `reviewer.md`. The report is in `~/.foreman/replay/STAMP/report.md` and `report.json`, with tokens, minutes, triage action and risk, review verdict, and how many of the first review's blocking findings were found again (same file, within 10 lines). `cases.json` beside it lets a later run use the same cases.

It reads the database and Foreman's local mirrors without fetching, and writes nothing to the database, GitHub or Slack. It does not build or test anything, never calls the paid OpenAI API, and does not judge whether a new finding is right. The end of each report lists what else it leaves out.

## Phases and gates

Foreman starts by only watching, and moves forward by itself when every check for the current phase passes. Moving forward turns on more repositories, so it can begin merging without another word from you. It sends a message each time. `foreman rollout` shows the current checks. `foreman rollout --advance` skips them.

| Phase | What runs | Checks before the next phase |
|---|---|---|
| 1, watching only | Reads GitHub and records what it would do | 72 hours, no unexplained stall in the last 3 days, at least 24 hourly comparisons with GitHub and all matching |
| 2, one repository | `ctxd` | 20 merged jobs, plus the quality checks |
| 3, goals and three repositories | adds `skills-catalog` and `research-mcp` | one goal from a short prompt and one from a full spec finished, one provider covering for the other, plus the quality checks |
| 4, all repositories | five more a day | every repository enabled, 14 days, 90th percentile from PR to merge under 4 hours, plus the quality checks |
| 5, ready for the Mac Studio | | |

The quality checks are 99% of workers confirmed within 90 seconds, median review under 800,000 tokens, no duplicate pull request and no merge that broke a default branch.

`foreman enable ctxd` and `foreman disable ctxd` override the phase for one repository. A repository you disable stays off until you enable it again.

## Back up and restore

The daemon copies its database to `~/.foreman/backups` every hour: `hourly-00.db` to `hourly-23.db`, overwritten each day, and 30 `daily-YYYYMMDD.db` files. These stay on the same disk. The S3 bucket in [deploy/aws](deploy/aws/README.md) is for offsite copies, but Foreman does not encrypt or upload them yet.

Copy `config.json` somewhere safe yourself. The database backup does not include it.

To restore, stop the services, put a backup in place and install them again. Change the file name to the copy you want.

```sh
cd ~/Documents/GitHub/foreman
sh deploy/install.sh remove
mkdir -p ~/.foreman/before-restore
mv ~/.foreman/state/foreman.db* ~/.foreman/before-restore/
cp ~/.foreman/backups/hourly-09.db ~/.foreman/state/foreman.db
sh deploy/install.sh
```

Anything that happened after the backup is missing from the database, so look over open pull requests afterwards.

If no backup is left, start with an empty database and rebuild what GitHub still knows:

```sh
foreman rebuild
```

It makes jobs from the open issues and joins them to Foreman's own open pull requests. Those are tested and reviewed again, and you are asked before each merge. Taught rules, goals, answers, spending and the order between issues of one plan are not in GitHub, so only a backup brings them back. A goal that was filed as an issue is parked, because planning it again could file its issues twice. No repository is turned on; the reply lists the ones to enable. After a lost database Foreman first waits about three minutes, in case another Mac was at work, so a rebuild before that is refused. If the reply says to rebuild again, run the command once more before you turn any repository on. The command can take several minutes.

## Move to a Mac Studio

Only one Mac may run Foreman at a time. A small file on the `foreman/owner-marker` branch of this repository says which one, by an id that does not name the Mac. A second Mac only watches: it reads GitHub and shows its status, and starts no work. The two databases do not follow each other. So stop the old Mac before you copy its database, as in the steps below. Work it does after the copy is unknown to the new Mac, which then builds it again. If the old Mac is gone, [restore](#back-up-and-restore) its latest backup and run `foreman own`. A Mac that loses the role stops its workers within about a minute, and the new one waits a few minutes before it starts. An old Mac that cannot reach GitHub may keep its workers for up to an hour, but it pushes, merges and starts nothing until it has read the file again. The GitHub App needs write access to the repository that `marker_repo` in `config.json` names.

On the new Mac:

1. Turn off sleep and have it restart after a power cut: `sudo pmset -a sleep 0 disksleep 0 womp 1 autorestart 1`. Keep FileVault on, and turn on Remote Login so you can unlock it after a restart.
2. Install Python 3.13, `git`, `gh`, `claude`, `codex` and `openclaw`. Sign in to `gh`, `claude` and `codex`.
3. Add the GitHub App private key to the Keychain under the service name `openclaw-ops-assist/private-key`, stored as base64.
4. On the old Mac, run `sh deploy/install.sh remove` in this repository. That stops Foreman there and leaves its files in place.
5. On the new Mac, clone this repository. Copy `config.json` and every file named `state/foreman.db*` from the old Mac's `~/.foreman` into the same places, then run `sh deploy/install.sh`.
6. Run `foreman own` on the new Mac.
7. Check `foreman status`, and start with 4 workers. Raise `max_workers` to 8 after two clean days.

Keep the old Mac as a standby. Once the new one works, you may install its services again, because it only watches and sends no heartbeat. Test a restore there and one pulled plug.

## Turn it off and return to the old pipeline

Stop and uninstall the services:

```sh
cd ~/Documents/GitHub/foreman
sh deploy/install.sh remove
```

The old pipeline skips the repositories listed in `~/.foreman/state/owned.json`. Move that file aside so it takes them back:

```sh
mv ~/.foreman/state/owned.json ~/.foreman/state/owned.json.off
```

Turn the old jobs back on. Then remove the `foreman` and `bot:skip` labels, which keep other bots away from issues Foreman picked up. For each repository it ran:

```sh
gh issue list --repo kennylhilljr/ctxd --label foreman --state open --json number --jq '.[].number' |
  while read -r n; do
    gh issue edit "$n" --repo kennylhilljr/ctxd --remove-label foreman --remove-label bot:skip
  done
```

Open pull requests stay ordinary pull requests, so no work is lost.

## Development

See [AGENTS.md](AGENTS.md). Run the tests with `python3 -m unittest`.

To be listed as co-author on every commit Foreman makes for a job, and on every change it merges, set `co_author` in `~/.foreman/config.json` to `Name <email>`, with an email linked to your GitHub account, and restart with `sh deploy/install.sh`.

## License

MIT. See [LICENSE](LICENSE).
