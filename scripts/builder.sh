#!/bin/sh
# Rebuilds the NetSanctum image when the Control Center asks (app/core/builder.py).
#
# Runs in the `builder` service, the only one with the Docker socket. A request can
# choose which module repositories the image is built with, and nothing else: every
# line is checked here and the commands are fixed. A version that does not build,
# migrate or come up healthy is replaced by the one that was running, together with
# the database as it was: an old version cannot work on a newer schema.
set -u

REQUESTS="${BUILDER_REQUESTS:-/requests}"
STATUS="${BUILDER_STATUS:-/status}"
SERVICES="web worker"
# The egress proxy reads its allowlist from the modules in the same image.
[ "${BROWSER_RUNTIME_ENABLED:-1}" != 1 ] || SERVICES="$SERVICES browser-proxy"
MIGRATION="${COMPOSE_PROJECT_NAME:-netsanctum}-builder-migrate"
RESTORE_TRIES="${BUILDER_RESTORE_TRIES:-20}"
PATTERN='^https://[A-Za-z0-9.-]+(:[0-9]+)?(/[A-Za-z0-9._~-]+)+(#[A-Za-z0-9._/-]+)?$'

state() {
    printf 'id=%s\nphase=%s\nerror=%s\n' "$1" "$2" "${3:-}" > "$STATUS/state.tmp"
    mv "$STATUS/state.tmp" "$STATUS/state"
}

# Rewrites one .env line in place, so the file keeps its owner and mode.
set_env() {
    awk -v key="$1" -v value="$2" '
        index($0, key "=") == 1 { if (!seen) print key "=" value; seen = 1; next }
        { print }
        END { if (!seen) print key "=" value }
    ' .env > /tmp/env.new && cat /tmp/env.new > .env
    rm -f /tmp/env.new
}

# pip requirements in the list are the operator's own and are kept.
pip_requirements() {
    sed -n 's/^NETSANCTUM_EXTERNAL_MODULES=//p' .env | tail -n 1 | tr ',' '\n' |
        sed 's/^[[:space:]]*//; s/[[:space:]]*$//' | grep -v '^https://' | grep -v '^$'
}

# Runs the SQL on stdin. Connected to template1, because neither the database nor its
# copy can be copied, renamed or dropped while someone is connected to it.
sql() {
    # shellcheck disable=SC2016
    docker compose exec -T postgres sh -c \
        'psql -X -q -t -A -v ON_ERROR_STOP=1 -v db="$POSTGRES_DB" -v copy="${POSTGRES_DB}_previous" -v bad="${POSTGRES_DB}_failed" -U "$POSTGRES_USER" -d template1' \
        2>> "$STATUS/log"
}

drop_copy() {
    sql >> "$STATUS/log" << 'SQL'
DROP DATABASE IF EXISTS :"copy" WITH (FORCE);
DROP DATABASE IF EXISTS :"bad" WITH (FORCE);
SQL
}

# Made inside PostgreSQL, so no dump is written anywhere else. PostgreSQL shows it only
# once it is complete, and every build starts by dropping what an earlier one left:
# restore_database can trust the copy it finds.
copy_database() {
    sql >> "$STATUS/log" << 'SQL'
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname = :'db';
CREATE DATABASE :"copy" TEMPLATE :"db";
SQL
}

# Puts the copy back, if there is one. The swap is one transaction, so a second run
# after an interruption finds either the copy or nothing left to do.
restore_database() {
    copy="$(echo "SELECT 1 FROM pg_database WHERE datname = :'copy';" | sql)" || return 1
    [ "$copy" = 1 ] || return 0
    sql >> "$STATUS/log" << 'SQL'
DROP DATABASE IF EXISTS :"bad" WITH (FORCE);
SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE datname IN (:'db', :'copy');
BEGIN;
ALTER DATABASE :"db" RENAME TO :"bad";
ALTER DATABASE :"copy" RENAME TO :"db";
COMMIT;
DROP DATABASE :"bad" WITH (FORCE);
SQL
}

# $STATUS/rollback means that the application was stopped and the new version is not
# confirmed yet: the image on its first line, and on the second why the build ended.
# It outlives the builder, so an interrupted build does not leave the application down.
roll_back() {
    image="$(sed -n 1p "$STATUS/rollback")"
    docker image tag "$image:previous" "$image" >> "$STATUS/log" 2>&1 || return 1
    # It outlives a builder that was killed, and would migrate the restored database.
    docker rm -f "$MIGRATION" >> "$STATUS/log" 2>&1
    # shellcheck disable=SC2086
    docker compose stop $SERVICES >> "$STATUS/log" 2>&1
    # PostgreSQL may still be starting if the whole server was restarted.
    tries=0
    until restore_database; do
        tries=$((tries + 1))
        [ "$tries" -lt "$RESTORE_TRIES" ] || return 1
        sleep 3
    done
    # shellcheck disable=SC2086
    docker compose up -d --no-deps --force-recreate $SERVICES >> "$STATUS/log" 2>&1 || return 1
    rm -f "$STATUS/rollback"
}

# Ends a build that did not work out. If the way back fails too, the main loop repeats it.
give_up() {
    reason="$(sed -n 2p "$STATUS/rollback")"
    state "$1" restoring
    if roll_back; then
        state "$1" failed "$reason"
    else
        state "$1" failed "$reason; the previous version is not restored yet"
    fi
}

fail() {
    printf '%s\n%s\n' "$(sed -n 1p "$STATUS/rollback")" "$2" > "$STATUS/rollback.tmp"
    mv "$STATUS/rollback.tmp" "$STATUS/rollback"
    give_up "$1"
}

build() {
    id="$1"
    modules="$2"
    refresh="$(date +%s)"
    # Taken from the running container: that exact image is what to return to.
    container="$(docker compose ps -q web 2>> "$STATUS/log" | head -n 1)"
    [ -n "$container" ] || { state "$id" failed "web is not running"; return; }
    image="$(docker inspect -f '{{.Config.Image}}' "$container" 2>> "$STATUS/log")"
    running="$(docker inspect -f '{{.Image}}' "$container" 2>> "$STATUS/log")"
    if ! docker image tag "$running" "$image:previous" >> "$STATUS/log" 2>&1; then
        state "$id" failed "cannot keep the running image"
        return
    fi

    if ! drop_copy; then
        state "$id" failed "database copy"
        return
    fi

    state "$id" building
    if ! NETSANCTUM_EXTERNAL_MODULES="$modules" NETSANCTUM_EXTERNAL_REFRESH="$refresh" \
        docker compose build web >> "$STATUS/log" 2>&1; then
        state "$id" failed "build"
        return
    fi
    # From here on the application is stopped: what it wrote after the copy was made
    # would be lost on the way back. The worker goes first and finishes its tasks while
    # the pages still work.
    printf '%s\ninterrupted\n' "$image" > "$STATUS/rollback"
    state "$id" saving
    if ! docker compose stop worker >> "$STATUS/log" 2>&1 ||
        ! docker compose stop web >> "$STATUS/log" 2>&1 ||
        ! copy_database; then
        fail "$id" "database copy"
        return
    fi
    state "$id" migrating
    if ! docker compose run --rm --name "$MIGRATION" --no-deps -T migrate >> "$STATUS/log" 2>&1; then
        fail "$id" "migration"
        return
    fi
    state "$id" restarting
    # One at a time: a worker must not take up tasks for a version whose web process
    # does not even start.
    for service in $SERVICES; do
        if ! docker compose up -d --no-deps --force-recreate --wait --wait-timeout 180 "$service" >> "$STATUS/log" 2>&1; then
            docker compose logs --no-color --tail 30 "$service" >> "$STATUS/log" 2>&1
            fail "$id" "start"
            return
        fi
    done
    rm -f "$STATUS/rollback"
    set_env NETSANCTUM_EXTERNAL_MODULES "$modules"
    set_env NETSANCTUM_EXTERNAL_REFRESH "$refresh"
    state "$id" done
    drop_copy || echo "The copy of the database was not removed; the next build does it." >> "$STATUS/log"
}

handle() {
    file="$REQUESTS/request"
    [ -f "$file" ] && [ ! -L "$file" ] || return 0
    [ "$(wc -c < "$file")" -le 16384 ] || return 0
    content="$(cat "$file")"
    id="$(printf '%s\n' "$content" | sed -n '1s/^id=\([0-9a-f]\{16\}\)$/\1/p')"
    [ -n "$id" ] || return 0
    [ "$id" != "$(cat "$STATUS/last_id" 2>/dev/null)" ] || return 0
    # Recorded first: a build that dies with the builder is not repeated forever.
    printf '%s' "$id" > "$STATUS/last_id"
    : > "$STATUS/log"
    list="$(printf '%s\n' "$content" | sed '1d')"
    if printf '%s\n' "$list" | grep -v '^$' | grep -qvE "^module=${PATTERN#^}"; then
        state "$id" failed "request"
        return 0
    fi
    modules="$({ printf '%s\n' "$list" | sed -n 's/^module=//p'; pip_requirements; } | grep -v '^$' | paste -sd, -)"
    build "$id" "$modules"
}

mkdir -p "$STATUS"
# A restart in the middle of a build leaves no one working on it. One that had already
# stopped the application is finished by the loop below.
if [ ! -f "$STATUS/rollback" ] &&
    grep -qE '^phase=(building|restarting)$' "$STATUS/state" 2>/dev/null; then
    state "$(sed -n 's/^id=//p' "$STATUS/state")" failed "interrupted"
fi
# Separately from the work, so that a long build still shows a live builder.
(while :; do date +%s > "$STATUS/heartbeat.tmp" && mv "$STATUS/heartbeat.tmp" "$STATUS/heartbeat"; sleep 5; done) &
while :; do
    if [ -f "$STATUS/rollback" ]; then
        give_up "$(sed -n 's/^id=//p' "$STATUS/state")"
    else
        handle
    fi
    sleep 2
done
