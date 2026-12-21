#!/usr/bin/env bash
# Disposable Linux CI worker, unprivileged user. No production services or API keys.
set -euo pipefail
cd "$(dirname "$0")/.."
if [[ $(id -u) == 0 ]]; then echo 'Run as an unprivileged user.' >&2; exit 2; fi
umask 077
tmp=$(mktemp -d)
cleanup() {
  if [[ -n ${pid:-} ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" || true; fi
  if [[ -f "$tmp/pg/postmaster.pid" ]]; then "$pg/pg_ctl" -D "$tmp/pg" -m fast -w stop; fi
  rm -rf -- "$tmp"
}
trap cleanup EXIT
uv venv --python 3.12 "$tmp/app"
uv venv --python 3.12 "$tmp/services"
py="$tmp/app/bin/python"
uv pip install --python "$py" -e '.[dev,trace,agent,rag,memory]'
# Keep server packages out of the application's Python dependency graph.
uv pip install --python "$tmp/services/bin/python" pgserver==0.1.4 redislite==6.2.912183
pg="$tmp/services/lib/python3.12/site-packages/pgserver/pginstall/bin"
"$py" examples/download_bge.py models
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
export TRAVEL_TEST_BGE_DIR="$PWD/models"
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
"$py" -m pytest -q -rs --junitxml="$tmp/results.xml"
"$py" - "$tmp/results.xml" <<'PY'
import sys
from xml.etree import ElementTree
if ElementTree.parse(sys.argv[1]).find(".//skipped") is not None:
    raise SystemExit("Incomplete cloud check: skipped test")
PY
TRAVEL_DISPOSABLE_STACK=1 "$py" scripts/cloud_smoke.py
"$py" -m evals.policy_cases --models models
