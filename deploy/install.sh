#!/bin/sh
# Copies this checkout to ~/.foreman/app and starts Foreman's launchd jobs from there, so editing the checkout never
# changes the running system. Remove the jobs with: deploy/install.sh remove
set -eu
root=$(cd "$(dirname "$0")/.." && pwd -P)
home="${FOREMAN_HOME:-$HOME/.foreman}"
python="${FOREMAN_PYTHON:-$(command -v python3)}"
agents="$HOME/Library/LaunchAgents"
domain="gui/$(id -u)"
quote() { printf "'%s'" "$(printf %s "$1" | sed "s/'/'\\\\''/g")"; }
command="$HOME/.local/bin/foreman"

if [ "${1:-}" != remove ]; then
	"$python" -c 'import sys; sys.exit(sys.version_info < (3, 13))' || {
		echo "$python is not Python 3.13 or newer. Set FOREMAN_PYTHON to one that is." >&2
		exit 1
	}
	mkdir -p "$home/logs" "$agents"
	chmod 700 "$home"
	new="$home/app.new"
	mkdir -p "$new"
	rsync -a --delete --exclude __pycache__ "$root/foreman" "$root/ui" "$root/prompts" "$root/schemas" "$root/bin" "$new/"
	FOREMAN_HOME="$home" PYTHONPATH="$new" "$python" -c "import foreman.daemon, foreman.web, foreman.watch, foreman.cli"
	mkdir -p "$home/app"
	rsync -a --delete "$new/" "$home/app/"
	mkdir -p "$HOME/.local/bin"
	printf '#!/bin/sh\nexport FOREMAN_HOME=%s FOREMAN_PYTHON=%s\nexec sh "$FOREMAN_HOME/app/bin/foreman" "$@"\n' \
		"$(quote "$home")" "$(quote "$python")" >"$command"
	chmod 755 "$command"
else
	rm -f "$command"
fi

for name in foremand foreman-web foreman-watch; do
	label="com.kennylhilljr.$name"
	launchctl bootout "$domain/$label" 2>/dev/null || true
	if [ "${1:-}" = remove ]; then
		rm -f "$agents/$label.plist"
		echo "removed $label"
		continue
	fi
	mkdir -p "$home/logs" "$agents"
	chmod 700 "$home"
	sed -e "s|@ROOT@|$home/app|g" -e "s|@HOME@|$HOME|g" -e "s|@FOREMAN_HOME@|$home|g" -e "s|@PYTHON@|$python|g" \
		"$root/deploy/launchd/$label.plist" >"$agents/$label.plist"
	plutil -lint -s "$agents/$label.plist"
	# A job that was just removed can take a moment to leave launchd.
	n=0
	until launchctl bootstrap "$domain" "$agents/$label.plist" 2>/dev/null; do
		n=$((n + 1))
		[ "$n" -lt 10 ] || {
			echo "could not start $label" >&2
			exit 1
		}
		sleep 1
	done
	echo "started $label"
done
