#!/usr/bin/env bash
# Encrypted backup of the bot's database (F-58). Cron and restore: docs/SETUP.md.
#
# Settings, from the environment; the defaults are those of the server:
#   BACKUP_DIR        folder of the copies     ~/backups
#   BACKUP_PASS_FILE  encryption passphrase    ~/.backup-pass
#   BACKUP_KEEP_DAYS  days a copy is kept      14
#   BACKUP_SEND_SECONDS  longest wait for the sending to Telegram   180;
#                        a wrong value does not stop the copy, 180 is taken
#   ASSISTANT_DIR     docker-compose.yml       the repository of this script,
#                                              else ~/assistant
#
# Cron runs a copy of this file outside the repository (~/backup.sh): a rollback of
# the bot to an older commit does not stop the backups.
#
# The dump goes from the database container straight into gpg: it is never on disk
# unencrypted. Old copies are removed only after the new one has been read back.
# Once a month, with the first copy of the month, the bot sends the encrypted file to its
# owner in Telegram (F-59, ADR-047); it is switched off by BACKUP_TO_TELEGRAM=false in the
# .env of the bot. The month of the last sent copy is in ~/.backup-sent: without this file
# the next copy is sent.
set -euo pipefail
shopt -s nullglob
umask 077
# cron has a short PATH.
export PATH="$PATH:/usr/local/bin:/usr/bin:/bin"

say() { printf '%s %s\n' "$(date -Is)" "$*"; }
fail() {
    say "FAILED: $*" >&2
    exit 1
}

backup_dir=${BACKUP_DIR:-$HOME/backups}
pass_file=${BACKUP_PASS_FILE:-$HOME/.backup-pass}
keep_days=${BACKUP_KEEP_DAYS:-14}
send_seconds=${BACKUP_SEND_SECONDS:-180}
sent_file=$HOME/.backup-sent
script=$(readlink -f -- "${BASH_SOURCE[0]}")
repository=$(dirname -- "$(dirname -- "$script")")
[[ -f $repository/docker-compose.yml ]] || repository=$HOME/assistant
assistant_dir=${ASSISTANT_DIR:-$repository}

[[ $keep_days =~ ^[1-9][0-9]{0,4}$ ]] || fail "BACKUP_KEEP_DAYS must be a number of days, from 1"
[[ $send_seconds =~ ^[1-9][0-9]{0,4}$ ]] || {
    say "WARNING: BACKUP_SEND_SECONDS must be a number of seconds, from 1; taking 180" >&2
    send_seconds=180
}
for tool in docker gpg flock; do
    command -v "$tool" >/dev/null || fail "$tool is not installed"
done
[[ -d $backup_dir ]] || fail "no folder $backup_dir; create it: mkdir -m 700 -p $backup_dir"
[[ -f $pass_file && -r $pass_file ]] || fail "no readable passphrase file $pass_file"
# gpg takes the first line. It is not read into a variable, so no trace can print it.
head -n 1 -- "$pass_file" | grep -q '[^[:space:]]' || fail "the first line of $pass_file is empty"

backup_dir=$(readlink -f -- "$backup_dir")
pass_file=$(readlink -f -- "$pass_file")
cd -- "$assistant_dir" || fail "no folder $assistant_dir"

# One backup at a time; the lock is on the folder itself and ends with the process.
exec 9<"$backup_dir"
flock -n 9 || fail "another backup into $backup_dir is running"

gpg_run() {
    gpg --batch --no-tty --quiet --pinentry-mode loopback --no-symkey-cache \
        --passphrase-file "$pass_file" "$@"
}
# A command inside the database container: the database name and user are known
# there, and its pg_dump is of the same version as the server.
db() { docker compose exec -T db sh -c "$@"; }

today=$(date +%F)
oldest=$(date -d "$keep_days days ago" +%F)
week_ago=$(date -d "7 days ago" +%F)
out=$backup_dir/assistant-$today.dump.gpg
tmp=$(mktemp "$out.XXXXXX.tmp") || fail "cannot write into $backup_dir"
trap 'rm -f -- "$tmp"' EXIT

db 'exec pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' </dev/null |
    gpg_run --yes --symmetric --cipher-algo AES256 -o "$tmp" ||
    fail "the copy was not made: see the message above (database, gpg or disk space)"

# Read the new copy back: its list of contents, then all of its data.
listing=$(gpg_run --decrypt "$tmp" |
    db 'pg_restore --list; status=$?; cat >/dev/null; exit $status') ||
    fail "the new copy cannot be read back"
grep -q ' TABLE DATA public alembic_version ' <<<"$listing" ||
    fail "the database has no tables of the bot (empty or a wrong one)"
gpg_run --decrypt "$tmp" |
    db 'pg_restore -f /dev/null; status=$?; cat >/dev/null; exit $status' ||
    fail "the data of the new copy cannot be read back"

mv -fT -- "$tmp" "$out" || fail "cannot save $out"

# Only files this script names, by the date in the name. A later time of the file
# (a manual copy, a restore of the folder) changes nothing.
#
# Old copies go only while a newer one of at least a week is kept. After a break in
# the backups or a jump of the clock all copies are old at once: they stay until the
# new ones cover a week, so there is time to notice that the new ones are no good.
# Who keeps copies for less than a week has asked for less: only the age counts.
#
# Backups made too rarely never cover a week. So that the copies do not pile up, there
# are never more of them than daily backups leave after a break: those of keep_days, of
# today and of the week that has to pass. The oldest go first.
most=$((keep_days + 8))
total=0
expired=()
covered=
((keep_days >= 7)) || covered=yes
for copy in "$backup_dir"/assistant-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].dump.gpg; do
    [[ -f $copy && ! -L $copy ]] || continue
    day=${copy##*/assistant-}
    day=${day%.dump.gpg}
    total=$((total + 1))
    if [[ $day < $oldest ]]; then
        expired+=("$copy")
    elif [[ ! $day > $week_ago ]]; then
        covered=yes
    fi
done
kept=0
for copy in "${expired[@]}"; do # from the oldest
    if [[ -n $covered ]] || ((total > most)); then
        rm -f -- "$copy" || fail "cannot remove $copy; the new copy $out is saved"
        say "removed $copy"
        total=$((total - 1))
    else
        kept=$((kept + 1))
    fi
done
((kept == 0)) ||
    say "kept $kept copies older than $keep_days days: the newer ones do not cover a week yet"
# Unfinished files of runs that were killed.
for left in "$backup_dir"/assistant-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].dump.gpg*.tmp; do
    [[ -f $left && ! -L $left ]] && rm -f -- "$left"
done

say "ok $out"

# The copy leaves the server too: the bot sends this very file to its owner (F-59). The
# module in the container has the token, this script does not. The copy is made whatever
# happens here, so the exit status stays 0: an update goes on, and an older bot without
# the module, or a stopped one, only leaves a line in the log.
exec 9<&- # a slow sending does not hold up the next backup
month=${today%-*}
if [[ $(cat -- "$sent_file" 2>/dev/null || true) == "$month" ]]; then
    say "not sent to Telegram: a copy was already sent in $month"
    exit 0
fi
started=$SECONDS
exec 8< <(
    exec 2>&1 <"$out"
    # By the size the module notices a transfer that broke off halfway.
    size=$(stat -Lc %s /dev/stdin)
    exec timeout -k 10 "$send_seconds" docker compose exec -T app \
        python -m app.backup_send "${out##*/}" "$size"
)
sender=$!
# `timeout` is in a process group of its own, so Ctrl-C reaches only this script. The exit
# status is that of an interrupted command: an update does not go on after it.
trap 'kill "$sender" 2>/dev/null || true
    say "stopped while sending to Telegram; the copy $out is saved" >&2
    exit 130' INT
note=
while IFS= read -r line <&8 || [[ -n $line ]]; do
    [[ -z $line ]] || note=$line
done
status=0
wait "$sender" || status=$?
trap - INT
if ((status == 0)); then
    say "$note"
    # A copy that failed or was switched off does not count: the next one is sent.
    if [[ $note == "sent to Telegram"* ]]; then
        { printf '%s\n' "$month" >"$sent_file"; } 2>/dev/null ||
            say "WARNING: cannot write $sent_file: the next copy will be sent too" >&2
    fi
else
    # 124 and 137 come from `timeout`, but 137 also from a process killed in the container.
    if ((status == 124 || status == 137)); then
        if ((SECONDS - started >= send_seconds)); then
            note="no answer in $send_seconds seconds"
        else
            note="the sending was killed: the bot restarted or the memory ran out"
        fi
    fi
    say "WARNING: the copy was not sent to Telegram: ${note:-exit status $status}" >&2
fi
