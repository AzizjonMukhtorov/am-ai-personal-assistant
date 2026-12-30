#!/usr/bin/env bash
# Deploys origin/main to the server; runs on the owner's PC.
#
#   deploy.sh [USER@HOST]     the default is in .git/deploy-target, which is not committed
#
# The commands of the update are the block `<!-- update -->` of docs/SETUP.md, so there is one
# description of it. A rollback is never done here: it replaces data and is up to the owner.
#
# Exit code: 0 the new version runs; 1 the bot was not touched; 2 look at the bot.
set -euo pipefail

say() { printf '%s\n' "$*"; }
fail() {
    say "FAILED: $2" >&2
    exit "$1"
}

cd -- "$(dirname -- "$(readlink -f -- "${BASH_SOURCE[0]}")")/.."
target=${1:-$(cat "$(git rev-parse --git-common-dir)/deploy-target" 2>/dev/null || true)}
[[ $target =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*(@[A-Za-z0-9][A-Za-z0-9.-]*)?$ ]] ||
    fail 1 "no server: python3 .claude/hooks/plan_review.py deploy USER@HOST"
remote() {
    ssh -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30 "$target" "$1" </dev/null
}

git fetch -q origin main || fail 1 "cannot fetch origin/main"
[[ -z $(git status --porcelain) ]] || fail 1 "there are uncommitted changes"
new=$(git rev-parse HEAD)
[[ $new == "$(git rev-parse origin/main)" ]] || fail 1 "HEAD is not origin/main"
update=$(git show HEAD:docs/SETUP.md | awk '
    /^<!-- update -->$/ { found = 1; next }
    found && /^```bash$/ { inside = 1; next }
    inside && /^```$/ { exit }
    inside')
[[ -n $update ]] || fail 1 "docs/SETUP.md has no update block"

old=$(remote 'cd ~/assistant && git rev-parse HEAD') || fail 1 "the server does not answer"
git merge-base --is-ancestor "$old" "$new" 2>/dev/null ||
    fail 1 "the server has a commit that is not in main: $old"
remote 'cd ~/assistant && git symbolic-ref -q HEAD >/dev/null' ||
    fail 1 "the server was rolled back to ${old:0:7}: the owner decides when to update it"
[[ -z $(remote 'cd ~/assistant && git status --porcelain --untracked-files=no') ]] ||
    fail 1 "files in ~/assistant were changed on the server"

# After a failed build the bot still runs an older commit than ~/assistant has: the update
# keeps it in ~/.bot-commit until the new version is started.
runs=$(remote 'cat ~/.bot-commit 2>/dev/null || git -C ~/assistant rev-parse HEAD') ||
    fail 1 "the server does not answer"

if [[ $old == "$new" ]]; then
    # Maybe only the build failed last time; the copy of before it is there already.
    say "the server already has ${new:0:7}, building it again"
    remote 'cd ~/assistant && docker compose up -d --build && rm -f ~/.bot-commit' ||
        fail 2 "the build or the start failed"
else
    say "updating ${runs:0:7} -> ${new:0:7}"
    # The first time the update replaces the owner's own backup script.
    remote '[ -e ~/restore.sh ] || [ -e ~/backup-old.sh ] || cp ~/backup.sh ~/backup-old.sh' ||
        fail 1 "cannot keep the old backup script"
    if ! remote "$update"; then
        [[ $(remote 'cd ~/assistant && git rev-parse HEAD') == "$old" ]] &&
            fail 1 "the update stopped before the new code: ${runs:0:7} still runs"
        fail 2 "the update stopped after the new code had come"
    fi
fi
[[ $(remote 'cd ~/assistant && git rev-parse HEAD') == "$new" ]] ||
    fail 2 "the server has another commit than ${new:0:7}"

# Started: the bot polls Telegram, and a little later it is the same run of the container.
state='cd ~/assistant && id=$(docker compose ps -aq app) &&
    docker inspect -f "{{.State.Status}} {{.RestartCount}} {{.State.StartedAt}}" "$id"'
polls='cd ~/assistant && id=$(docker compose ps -aq app) &&
    docker logs --since "$(docker inspect -f "{{.State.StartedAt}}" "$id")" "$id" 2>&1 |
    grep -c "Run polling for bot"'
pause=${DEPLOY_PAUSE:-5}
started=
for _ in {1..24}; do
    if [[ $(remote "$polls" || true) =~ ^[1-9] ]]; then
        started=$(remote "$state") && break
    fi
    sleep "$pause"
done
[[ $started == running* ]] || fail 2 "the bot has not started"
sleep "$((pause * 4))"
[[ $(remote "$state") == "$started" ]] || fail 2 "the bot restarts"

remote 'copy=$(ls -t ~/backups/*.dump.gpg | head -n 1) && ~/restore.sh --check "$copy"' ||
    fail 2 "the bot runs, but its last copy cannot be restored"
say "ok ${new:0:7} runs on the server, before it: ${runs:0:7}"
