#!/usr/bin/env bash
# Single-host deployment. Never source the secrets file as shell code.
set -euo pipefail
set +x
umask 077
cd "$(dirname "$0")/.."
file=.env.cloud
secret() { od -An -N32 -tx1 /dev/urandom | tr -d ' \n'; }
init_config() {
    if [[ ! -e "$file" ]]; then
        local tmp
        tmp=$(mktemp .env.cloud.XXXXXX)
        {
            printf 'TRAVEL_TOKEN=%s\n' "$(secret)"
            printf 'TRAVEL_PG_PASSWORD=%s\n' "$(secret)"
            printf 'TRAVEL_CACHE_PASSWORD=%s\n' "$(secret)"
            printf 'TRAVEL_MODEL=\nTRAVEL_MODEL_KEY=\nTRAVEL_MODEL_URL=https://dashscope.aliyuncs.com/compatible-mode/v1\n'
            printf 'TRAVEL_TRACING=0\nLANGFUSE_BASE_URL=\nLANGFUSE_PROJECT_ID=\nLANGFUSE_SECRET_KEY=\n'
        } > "$tmp"
        ln "$tmp" "$file"
        rm "$tmp"
        echo "Created $file with private credentials. Keep a secure backup."
    fi
    [[ -f "$file" && ! -L "$file" ]] || { echo "Invalid $file" >&2; exit 1; }
    if [[ "$action" != migration-check && "$action" != check-live ]]; then chmod 600 "$file"; fi
}
# Avoid ambient developer settings overriding this deployment's database or token.
unset TRAVEL_WEATHER_PROVIDER TRAVEL_RAG_PROFILE SILICONFLOW_API_KEY AMAP_WEB_KEY QWEATHER_HOST QWEATHER_API_KEY TAVILY_API_KEY
unset TRAVEL_AUTH_MODE TRAVEL_ACCOUNTS TRAVEL_JOURNAL_BACKEND
unset TRAVEL_TOKEN TRAVEL_PG_PASSWORD TRAVEL_CACHE_PASSWORD TRAVEL_MODEL TRAVEL_MODEL_URL \
      TRAVEL_MODEL_KEY TRAVEL_TRACING LANGFUSE_PROJECT_ID LANGFUSE_BASE_URL LANGFUSE_SECRET_KEY
compose() { docker compose --project-name travel-agent --env-file "$file" -f compose.yaml "$@"; }
probe_jev() {
    # Probe public documentation only. No credentials and no inference requests.
    local code
    code=$(curl -q -sS --proto '=https' --connect-timeout 5 --max-time 15 \
        -o /dev/null -w '%{http_code}' https://jevmodel.org/docs/) || return 1
    echo "JevModel public docs: HTTP $code (API authentication not tested)"
    [[ "$code" == 200 ]]
}
action=${1:-up}
case "$action" in
    network) probe_jev; exit ;;
    init) init_config; exit ;;
    up|check|backup|check-live|verify-state|verify-tool|verify-live|migration-check|status|stop) ;;
    *) echo "Usage: bash scripts/deploy.sh [network|init|up|check|backup|check-live|verify-state|verify-tool|verify-live|migration-check|status|stop]" >&2; exit 2 ;;
esac
if [[ ! -f "$file" ]]; then
    if [[ "$action" != up ]]; then echo "Missing $file. Use init for a new deployment." >&2; exit 1; fi
    docker info >/dev/null
    if [[ -n $(docker volume ls -q --filter label=com.docker.compose.project=travel-agent) ]]; then
        echo "Existing volumes found. Restore $file before starting." >&2
        exit 1
    fi
fi
init_config
compose config --quiet
case "$action" in
    check) echo "Compose configuration valid." ;;
    backup)
        target=$(mktemp -d "$HOME/travel-backup.XXXXXXXX")
        cp "$file" "$target/.env.cloud"
        compose exec -T postgres pg_dump -U travel -d travel -Fc > "$target/postgres.dump"
        compose exec -T postgres pg_restore --list < "$target/postgres.dump" > /dev/null
        compose exec -T api python - > "$target/journal.sqlite3" <<'PYBACKUP'
import os, shutil, sqlite3, sys, tempfile
from contextlib import closing
from pathlib import Path

source = Path(os.environ["TRAVEL_DB"])
if os.getenv("TRAVEL_JOURNAL_BACKEND") == "postgres" and not source.exists():
    sys.exit(0)
with tempfile.TemporaryDirectory() as folder:
    path = Path(folder) / "snapshot.db"
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as db:
        with closing(sqlite3.connect(path)) as dest:
            db.backup(dest)
            if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                raise SystemExit("SQLite snapshot validation failed")
    with path.open("rb") as snapshot:
        shutil.copyfileobj(snapshot, sys.stdout.buffer)
PYBACKUP
        if [[ ! -s "$target/journal.sqlite3" ]]; then rm "$target/journal.sqlite3"; fi
        (cd "$target" && sha256sum .env.cloud ./* > SHA256SUMS)
        echo "Local backup ready in $target"
        ;;
    check-live)
        active=$(compose exec -T api python -c '
import os
mode = os.getenv("TRAVEL_AUTH_MODE", "legacy")
db = os.getenv("TRAVEL_JOURNAL_BACKEND", "sqlite")
print(mode + "/" + db if mode == "legacy" and db in ("sqlite", "postgres") else "other")
')
        compose config --format json | python3 scripts/verify_release.py --check "$active"
        ;;
    verify-state)
        echo "使用独立缓存键和合成行程，会保留两条测试回执。"
        compose exec -T api python - --state < scripts/verify_release.py
        ;;
    verify-tool)
        echo "向常驻 /ask 发送合成问题，可能产生模型和工具费用。"
        compose exec -T api python - --tool < scripts/verify_release.py
        ;;
    verify-live)
        echo "使用合成样例验收常驻服务，会保留测试回执并调用可能计费的外部 API。"
        compose exec -T api python - --live < scripts/verify_external.py
        compose exec -T api python - < scripts/verify_cloud.py
        echo "常驻服务验收通过。"
        ;;
    migration-check)
        [[ -f backend/src/travel/migrate.py ]] || exit 2
        compose run --rm --no-deps --pull never -T \
            --volume "$PWD/backend/src/travel:/candidate/travel:ro" \
            -e PYTHONPATH=/candidate -e TRAVEL_MODEL_KEY= -e LANGFUSE_SECRET_KEY= \
            -e TRAVEL_TOKEN= -e TRAVEL_ACCOUNTS= -e TRAVEL_REDIS_URL= \
            -e SILICONFLOW_API_KEY= -e AMAP_WEB_KEY= -e TAVILY_API_KEY= -e QWEATHER_API_KEY= \
            api python -m travel.migrate
        ;;
    up)
        probe_jev || echo "JevModel connectivity not confirmed. Optional shadow benchmark stays off." >&2
        compose up --detach --build --wait --wait-timeout 1200
        compose exec -T api python - <<'PY'
import json, os, urllib.request, urllib.error
req = urllib.request.Request("http://127.0.0.1:8000/api/v1/preferences",
    headers={"Authorization": "Bearer " + os.environ["TRAVEL_TOKEN"]})
if os.environ.get("TRAVEL_AUTH_MODE") == "accounts":
    try:
        urllib.request.urlopen(req, timeout=10).close()
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            print("API ready on 127.0.0.1:8000, legacy token rejected. Verify each account separately.")
            raise SystemExit(0)
    raise SystemExit("Legacy credential isolation check failed")
with urllib.request.urlopen(req, timeout=10) as result:
    if "version" not in json.load(result):
        raise SystemExit("Authenticated preference check failed")
print("API and preference store ready on 127.0.0.1:8000")
PY
        ;;
    status) compose ps ;;
    stop) compose stop ;;
esac
