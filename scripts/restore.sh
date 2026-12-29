#!/usr/bin/env bash
# Restore of a copy made by backup.sh (F-58). How and when: docs/SETUP.md.
#
#   restore.sh FILE              into an empty database of the bot
#   restore.sh --replace FILE    replace the data of the bot; the bot must be stopped
#   restore.sh --check FILE      try the copy in a temporary database, change nothing
#
# Settings, from the environment:
#   BACKUP_PASS_FILE  encryption passphrase    ~/.backup-pass
#   ASSISTANT_DIR     docker-compose.yml       the repository of this script,
#                                              else ~/assistant
set -euo pipefail
umask 077
export PATH="$PATH:/usr/local/bin:/usr/bin:/bin"

usage="usage: restore.sh [--replace | --check] FILE.dump.gpg"
say() { printf '%s %s\n' "$(date -Is)" "$*"; }
fail() {
    say "FAILED: $*" >&2
    exit 1
}

mode=empty
case ${1-} in
--replace | --check)
    mode=${1#--}
    shift
    ;;
esac
[[ $# -eq 1 && $1 != -* ]] || fail "$usage"

pass_file=${BACKUP_PASS_FILE:-$HOME/.backup-pass}
script=$(readlink -f -- "${BASH_SOURCE[0]}")
repository=$(dirname -- "$(dirname -- "$script")")
[[ -f $repository/docker-compose.yml ]] || repository=$HOME/assistant
assistant_dir=${ASSISTANT_DIR:-$repository}

for tool in docker gpg setsid; do
    command -v "$tool" >/dev/null || fail "$tool is not installed"
done
[[ -f $1 && -r $1 ]] || fail "no readable file $1"
[[ -f $pass_file && -r $pass_file ]] || fail "no readable passphrase file $pass_file"
head -n 1 -- "$pass_file" | grep -q '[^[:space:]]' || fail "the first line of $pass_file is empty"

file=$(readlink -f -- "$1")
pass_file=$(readlink -f -- "$pass_file")
cd -- "$assistant_dir" || fail "no folder $assistant_dir"

gpg_run() {
    gpg --batch --no-tty --quiet --pinentry-mode loopback --no-symkey-cache \
        --passphrase-file "$pass_file" "$@"
}
db() { docker compose exec -T db sh -c "$@"; }
# The same in a session of its own: a lost SSH connection or Ctrl-C ends every command of
# the terminal at once, and these must finish for no temporary database to be left.
db_to_the_end() { setsid -w docker compose exec -T db sh -c "$@"; }
sql() { # database, statements (one transaction)
    db 'exec psql -X -U "$POSTGRES_USER" -d "$1" -v ON_ERROR_STOP=1 -qAt -c "$2"' sh "$1" "$2" \
        </dev/null
}
load() { # database
    gpg_run --decrypt "$file" |
        db 'pg_restore -U "$POSTGRES_USER" -d "$1" --single-transaction --exit-on-error
            status=$?; cat >/dev/null; exit $status' sh "$1"
}

# The whole file is checked before anything is touched.
gpg_run --decrypt "$file" >/dev/null || fail "cannot decrypt $file: wrong passphrase or damaged file"
name=$(db 'printf %s "$POSTGRES_DB"' </dev/null) ||
    fail "the database is unavailable; start it: docker compose up -d --wait db"
gpg_run --decrypt "$file" |
    db 'pg_restore -f /dev/null; status=$?; cat >/dev/null; exit $status' ||
    fail "$file is not a complete dump of a database"

if [[ $mode != check ]]; then
    running=$(docker compose ps -q --status running --status restarting --status paused app) ||
        fail "cannot tell whether the bot is running"
    [[ -z $running ]] || fail "the bot is running; stop it first: docker compose stop app"
fi

if [[ $mode == empty ]]; then
    ours="n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname !~ '^pg_toast'"
    objects=$(sql "$name" "SELECT
        (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE $ours)
      + (SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace WHERE $ours)
      + (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE $ours)") ||
        fail "cannot look into the database $name"
    [[ $objects == 0 ]] ||
        fail "the database $name is not empty; to replace its data run: restore.sh --replace FILE"
    load "$name" || fail "the restore did not finish; the database $name is left empty"
    say "ok restored $file into $name; start the bot: docker compose up -d"
    exit 0
fi

# --check and --replace restore into a new database next to the working one.
stamp=$(date -u +%Y%m%d%H%M%S)
new=restore_${stamp}_$$
drop_new() {
    trap '' HUP INT TERM
    db_to_the_end 'exec dropdb -U "$POSTGRES_USER" --if-exists --force "$1"' sh "$new" </dev/null ||
        say "the temporary database $new is left; remove it with dropdb" >&2
}
# A stop waits for the command that is running: a database that is still being created
# cannot be dropped, and nobody would drop it later. The trap stays to the end: a lost
# connection sends the signal twice, and the second one kills a shell without a trap
# before it has dropped the database.
trap drop_new EXIT
trap "trap '' HUP INT TERM; exit 1" HUP INT TERM
db_to_the_end 'exec createdb -U "$POSTGRES_USER" "$1"' sh "$new" </dev/null ||
    fail "cannot create a temporary database"
load "$new" || fail "the restore did not finish; the data of the bot is not changed"

if [[ $mode == check ]]; then
    found=$(sql "$new" "SELECT 'schema ' || (SELECT version_num FROM alembic_version)
        || ', tasks ' || (SELECT count(*) FROM tasks)
        || ', projects ' || (SELECT count(*) FROM projects)") ||
        fail "the copy restores, but the tables of the bot are not in it"
    say "ok $file restores: $found"
    exit 0
fi

# The working database keeps its data under another name; the two renames are one
# transaction, so the bot never finds a half of either.
old=${name}_before_${stamp}
sql postgres "SELECT pg_terminate_backend(pid) FROM pg_stat_activity
    WHERE datname IN ('$name', '$new') AND pid <> pg_backend_pid();
    ALTER DATABASE \"$name\" RENAME TO \"$old\";
    ALTER DATABASE \"$new\" RENAME TO \"$name\"" >/dev/null ||
    fail "cannot switch to the restored data; the data of the bot is not changed"
trap - EXIT
# No command to start the bot here: in a rollback the code has yet to go back, and the
# newer one would migrate the restored data again.
say "ok replaced the data with $file; the bot is still stopped, go on as in docs/SETUP.md"
say "the previous data is in the database $old; when it is not needed:"
say "  docker compose exec db sh -c 'dropdb -U \"\$POSTGRES_USER\" $old'"
