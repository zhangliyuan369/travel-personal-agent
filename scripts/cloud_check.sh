#!/usr/bin/env bash
# Disposable Linux CI worker, unprivileged user. No production services or API keys.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $(id -u) == 0 ]]; then echo 'Run as an unprivileged user.' >&2; exit 2; fi
umask 077
tmp=$(mktemp -d)
if command -v uv >/dev/null 2>&1; then
    create_venv() { uv venv --python 3.12 "$1"; }
    install_packages() { local venv=$1; shift; uv pip install --python "$venv/bin/python" "$@"; }
else
    python_bin=""
    for candidate in python3.12 python3.11 python3; do
        if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))'; then
            python_bin=$(command -v "$candidate")
            break
        fi
    done
    [[ -n "$python_bin" ]] || { echo '需要 uv 或 Python 3.11+。'; exit 2; }
    create_venv() { "$python_bin" -m venv "$1"; }
    install_packages() { local venv=$1; shift; "$venv/bin/python" -m pip install --disable-pip-version-check --no-input "$@"; }
fi
cleanup() {
  if [[ -n ${pid:-} ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" || true; fi
  if [[ -f "$tmp/pg/postmaster.pid" ]]; then "$pg/pg_ctl" -D "$tmp/pg" -m fast -w stop; fi
  rm -rf -- "$tmp"
}
trap cleanup EXIT
create_venv "$tmp/app"
create_venv "$tmp/services"
py="$tmp/app/bin/python"
install_packages "$tmp/app" -e '.[dev,trace,agent,memory]'
# Keep server packages out of the application's Python dependency graph.
install_packages "$tmp/services" pgserver==0.1.4 redislite==6.2.912183
pg="$($tmp/services/bin/python -c 'import pathlib, pgserver; print(pathlib.Path(pgserver.__file__).parent / "pginstall" / "bin")')"
"$py" -c 'import secrets; print(secrets.token_hex(24))' > "$tmp/pw"
read -r db_port cache_port < <("$py" - <<'PY'
from socket import socket
with socket() as a, socket() as b:
    for sock in (a, b):
        sock.bind(("127.0.0.1", 0))
    print(a.getsockname()[1], b.getsockname()[1])
PY
)
"$pg/initdb" -U travel -D "$tmp/pg" --auth=scram-sha-256 --pwfile="$tmp/pw" \
    --encoding=UTF8 --no-locale --no-sync > "$tmp/init.log"
"$pg/pg_ctl" -D "$tmp/pg" -l "$tmp/postgres.log" \
    -o "-c listen_addresses=127.0.0.1 -p $db_port -c unix_socket_directories=''" -w start
password=$(cat "$tmp/pw")
echo "requirepass $password" > "$tmp/redis.conf"
"$tmp/services/bin/redis-server" "$tmp/redis.conf" --port "$cache_port" --bind 127.0.0.1 \
    --appendonly no --save '' --dir "$tmp" > "$tmp/redis.log" 2>&1 &
pid=$!
export TRAVEL_TEST_REDIS_URL="redis://:$password@127.0.0.1:$cache_port/0"
export TRAVEL_TEST_POSTGRES_DSN="host=127.0.0.1 port=$db_port user=travel dbname=postgres password=$password"
"$py" - <<'PY'
import os
import time
import redis
cache = redis.Redis.from_url(os.environ["TRAVEL_TEST_REDIS_URL"], socket_timeout=1)
for _ in range(50):
    try:
        if cache.ping():
            break
    except redis.ConnectionError:
        time.sleep(0.1)
else:
    raise SystemExit("Redis did not start")
PY
"$py" -m pytest -q -rs -k 'not test_real_model_inference' --junitxml="$tmp/results.xml"
"$py" - "$tmp/results.xml" <<'PY'
import sys
from xml.etree import ElementTree
if ElementTree.parse(sys.argv[1]).find(".//skipped") is not None:
    raise SystemExit("Incomplete cloud check: skipped test")
PY
TRAVEL_DISPOSABLE_STACK=1 "$py" scripts/cloud_smoke.py
"$py" -m evals.policy_cases
"$py" -m evals.rag
"$py" -m evals.durable_recovery
