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

`foreman pause` stops new workers, test runs and every merge, Dependabot updates included. Workers that are already running finish. Pausing one repository stops its merges and new jobs there, though jobs already building carry on up to the merge. To turn Foreman off completely, run `sh deploy/install.sh remove`; nothing is pushed while the daemon is down.

`foreman park 12` stops one job and its worker. `foreman retry 12` runs it again, and `--switch` hands it to the other model.

## See status

```sh
foreman open
foreman status
foreman status --json
foreman rollout
```

`foreman canary claude` tests a provider after a sign-in or usage problem.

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

## Move to a Mac Studio

Only one Mac may run Foreman at a time, and nothing enforces that yet. Stop the services on the old Mac first and leave them stopped.

On the new Mac:

1. Turn off sleep and have it restart after a power cut: `sudo pmset -a sleep 0 disksleep 0 womp 1 autorestart 1`. Keep FileVault on, and turn on Remote Login so you can unlock it after a restart.
2. Install Python 3.13, `git`, `gh`, `claude`, `codex` and `openclaw`. Sign in to `gh`, `claude` and `codex`.
3. Add the GitHub App private key to the Keychain under the service name `openclaw-ops-assist/private-key`, stored as base64.
4. Clone this repository, copy `config.json` and the latest daily backup into `~/.foreman` (the backup goes to `state/foreman.db`), then run `sh deploy/install.sh`.
5. Check `foreman status`, and start with 4 workers. Raise `max_workers` to 8 after two clean days.

Keep the old Mac as a standby with its services stopped. Test a restore there and one pulled plug.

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

To be listed as co-author on every change Foreman merges for a job, set `co_author` in `~/.foreman/config.json` to `Name <email>`, with an email linked to your GitHub account, and restart with `sh deploy/install.sh`.

## License

MIT. See [LICENSE](LICENSE).
