#!/usr/bin/env bash
# Keep the app running, restarting it whenever it exits.
#
# Usage: deploy/run.sh <role>      role = laptop | tablet | tabs | tabs2 | tabs5e | galaxy-tab-s | galaxy-tab-s2 | dev
#
# laptop and the tablets run behind the shared-secret gate
# (OriginSecretMiddleware, active when YABAI_ORIGIN_SECRET is set) on port 8000.
# dev runs without that gate on port 8001 (protect it with Cloudflare Access
# instead). Settings per machine go in deploy/env.local (not in git);
# DJANGO_SECRET_KEY is required.
set -u

ROLE="${1:?usage: run.sh laptop|tablet|tabs|tabs2|tabs5e|galaxy-tab-s|galaxy-tab-s2|dev}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

# Load per-machine settings such as YABAI_ORIGIN_SECRET, DJANGO_SECRET_KEY, PORT.
if [ -f deploy/env.local ]; then
    set -a
    . deploy/env.local
    set +a
fi

case "$ROLE" in
    dev)
        PORT="${PORT:-8001}"
        # The dev copy sits behind Cloudflare Access, not the Worker's secret.
        unset YABAI_ORIGIN_SECRET
        ;;
    laptop | tablet | tabs | tabs2 | tabs5e | galaxy-tab-s | galaxy-tab-s2)
        PORT="${PORT:-8000}"
        ;;
    *)
        echo "unknown role: $ROLE" >&2
        exit 2
        ;;
esac

# gunicorn runs the Django app; threads (not async) keep searches concurrent.
APP="yabai_site.wsgi:application"
# yabai_site and dictionary live in ./django, a plain folder that is put on the import path here (the
# accounts replication commands and manage.py below import them too).
export PYTHONPATH="$ROOT/django:$ROOT/data${PYTHONPATH:+:$PYTHONPATH}"
THREADS="${YABAI_THREADS:-8}"
# Slow 32-bit tablets need a longer worker timeout for the pure-Python OpenCC.
TIMEOUT="${YABAI_TIMEOUT:-60}"
# A tablet can expose the app on its LAN/Tailscale address with YABAI_BIND=0.0.0.0.
BIND="${YABAI_BIND:-127.0.0.1}"

# Accounts replication (accounts/replication.py) is on for every serving role when
# YABAI_CONTROL_URL is set in deploy/env.local (the Worker route that names the
# global writer). dev never replicates. The role name is this host's name in the
# Worker's HOSTS list, so it must match the tunnel hostname <role>.yabaisearch.org.
REPL=0
if [ "$ROLE" != dev ] && [ -n "${YABAI_CONTROL_URL:-}" ]; then
    REPL=1
    export YABAI_REPL_NODE="$ROLE"
fi

# The app reports this in its X-Served-By header. A host can set its own
# display name in deploy/env.local; otherwise known roles get a pretty default.
if [ -z "${YABAI_SERVED_BY:-}" ]; then
    case "$ROLE" in
        tablet) YABAI_SERVED_BY="galaxy tab s5e" ;;
        tabs | galaxy-tab-s) YABAI_SERVED_BY="galaxy tab s" ;;
        tabs2 | galaxy-tab-s2) YABAI_SERVED_BY="galaxy tab s2" ;;
        tabs5e) YABAI_SERVED_BY="galaxy tab s5e" ;;
        *) YABAI_SERVED_BY="$ROLE" ;;
    esac
fi
export YABAI_SERVED_BY

# Pick the interpreter: the project's .venv first (what the laptop services
# use, and it works outside nix develop), then uv, then plain python (Termux).
if [ -x .venv/bin/python ]; then
    LAUNCH=(.venv/bin/python -m gunicorn)
elif command -v uv >/dev/null 2>&1; then
    LAUNCH=(uv run --no-sync gunicorn)
else
    LAUNCH=(python -m gunicorn)
fi

# Plain python for manage.py and the replication commands (same choice as above).
if [ -x .venv/bin/python ]; then
    PYRUN=(.venv/bin/python)
elif command -v uv >/dev/null 2>&1; then
    PYRUN=(uv run --no-sync python)
else
    PYRUN=(python)
fi

# NixOS has no system libstdc++, so opencc's compiled extension fails to import
# unless a gcc lib folder is on LD_LIBRARY_PATH. Inside `nix develop` the shell
# sets that; a systemd unit does not, and the service then dies at startup
# ("opencc_clib not found in Bazel runfiles"). Pick the first gcc lib folder
# where the import actually works, so a gcc update that changes the store hash
# cannot break the unit again. Non-Nix systems skip this block.
if [ -d /nix/store ] && ! "${PYRUN[@]}" -c "import opencc" >/dev/null 2>&1; then
    for lib_dir in /nix/store/*-gcc-*-lib/lib; do
        [ -e "$lib_dir/libstdc++.so.6" ] || continue
        if LD_LIBRARY_PATH="$lib_dir:${LD_LIBRARY_PATH:-}"             "${PYRUN[@]}" -c "import opencc" >/dev/null 2>&1
        then
            export LD_LIBRARY_PATH="$lib_dir:${LD_LIBRARY_PATH:-}"
            break
        fi
    done
fi

mkdir -p deploy/run
CHILD=""
SIDE=()   # background helpers (replication server and pull loop)
# On stop, take the app and the helpers down with us.
trap '[ -n "$CHILD" ] && kill "$CHILD" 2>/dev/null; for p in "${SIDE[@]:-}"; do [ -n "$p" ] && kill "$p" 2>/dev/null; done; exit 0' TERM INT

if [ "$REPL" = 1 ]; then
    # Answer the other hosts from the start, so they can pull from us whenever we
    # are the writer, even while the app below is still booting.
    "${PYRUN[@]}" -m accounts.replication serve &
    SIDE+=($!)
fi

FIRST=1
while true; do
    if [ "$REPL" = 1 ]; then
        # THE GATE: do not serve until the current writer's accounts database is in
        # place (a no-op when we ARE the writer). The first time we wait for the
        # Worker and the writer to answer; on later restarts (update.sh) we do not.
        WAIT=0
        [ "$FIRST" = 1 ] && WAIT="${YABAI_REPL_WAIT:-30}"
        "${PYRUN[@]}" -m accounts.replication catch-up --wait "$WAIT" \
            || echo "replication catch-up failed; serving the local copy" >&2
    fi
    if [ "$REPL" = 1 ] || [ "${YABAI_MIGRATE:-0}" = 1 ]; then
        # After catch-up: the installed copy may carry an older schema.
        "${PYRUN[@]}" manage.py migrate --noinput \
            || echo "migrate failed; check the log" >&2
    fi
    if [ "$REPL" = 1 ] && [ "$FIRST" = 1 ]; then
        # Only now start pulling, so it cannot race the catch-up above.
        "${PYRUN[@]}" -m accounts.replication pull &
        SIDE+=($!)
    fi
    FIRST=0

    # Bind to localhost only: cloudflared runs on the same machine.
    "${LAUNCH[@]}" "$APP" --bind "$BIND:$PORT" --workers 1 \
        --worker-class gthread --threads "$THREADS" --timeout "$TIMEOUT" &
    CHILD=$!
    # update.sh restarts the app through this file; start.py sets YABAI_PID_FILE so a second copy never replaces it.
    echo "$CHILD" > "${YABAI_PID_FILE:-deploy/run/gunicorn.pid}"
    wait "$CHILD"
    echo "app exited, restarting in 2s" >&2
    sleep 2
done
