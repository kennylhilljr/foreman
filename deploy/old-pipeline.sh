#!/bin/sh
# Turns the old build pipeline off or back on. Nothing is uninstalled.
#   deploy/old-pipeline.sh off   at the end of phase 4, when Foreman runs every repository
#   deploy/old-pipeline.sh on    to go back; also run: foreman pause
# The pull request reviewer, the skills freshness job and the OpenClaw gateway stay on.
set -eu
sweep=669d4929-dbce-4bb7-a38c-25cb3dec29c1
jobs="com.kennylhilljr.issue-code com.kennylhilljr.issue-intake com.kennylhilljr.issue-intake-queue
local.openclaw-ecc-orchestrator.inbox-processor"
domain="gui/$(id -u)"

case "${1:-}" in
off)
	openclaw cron disable "$sweep"
	for job in $jobs; do
		launchctl disable "$domain/$job"
		launchctl bootout "$domain/$job" 2>/dev/null || true
		echo "off: $job"
	done
	;;
on)
	for job in $jobs; do
		launchctl enable "$domain/$job"
		launchctl bootstrap "$domain" "$HOME/Library/LaunchAgents/$job.plist" 2>/dev/null || true
		echo "on: $job"
	done
	openclaw cron enable "$sweep"
	;;
*)
	echo "usage: $0 off|on" >&2
	exit 2
	;;
esac
