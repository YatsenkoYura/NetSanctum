#!/bin/sh
# Rebuilds the NetSanctum image when the Control Center asks (app/core/builder.py).
#
# Runs in the `builder` service, the only one with the Docker socket. A request can
# choose which module repositories the image is built with, and nothing else: every
# line is checked here and the commands are fixed. A version that does not build,
# migrate or come up healthy is replaced by the one that was running.
set -u

REQUESTS="${BUILDER_REQUESTS:-/requests}"
STATUS="${BUILDER_STATUS:-/status}"
SERVICES="web worker"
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

roll_back() {
    docker image tag "$1:previous" "$1" >> "$STATUS/log" 2>&1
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

    state "$id" building
    if ! NETSANCTUM_EXTERNAL_MODULES="$modules" NETSANCTUM_EXTERNAL_REFRESH="$refresh" \
        docker compose build web >> "$STATUS/log" 2>&1; then
        state "$id" failed "build"
        return
    fi
    state "$id" migrating
    if ! docker compose run --rm --no-deps -T migrate >> "$STATUS/log" 2>&1; then
        roll_back "$image"
        state "$id" failed "migration"
        return
    fi
    state "$id" restarting
    # shellcheck disable=SC2086
    if ! docker compose up -d --no-deps --force-recreate --wait --wait-timeout 180 $SERVICES >> "$STATUS/log" 2>&1; then
        roll_back "$image"
        # shellcheck disable=SC2086
        docker compose up -d --no-deps --force-recreate $SERVICES >> "$STATUS/log" 2>&1
        state "$id" failed "start"
        return
    fi
    set_env NETSANCTUM_EXTERNAL_MODULES "$modules"
    set_env NETSANCTUM_EXTERNAL_REFRESH "$refresh"
    state "$id" done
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
# A restart in the middle of a build leaves no one working on it.
if grep -qE '^phase=(building|migrating|restarting)$' "$STATUS/state" 2>/dev/null; then
    state "$(sed -n 's/^id=//p' "$STATUS/state")" failed "interrupted"
fi
# Separately from the work, so that a long build still shows a live builder.
(while :; do date +%s > "$STATUS/heartbeat.tmp" && mv "$STATUS/heartbeat.tmp" "$STATUS/heartbeat"; sleep 5; done) &
while :; do
    handle
    sleep 2
done
