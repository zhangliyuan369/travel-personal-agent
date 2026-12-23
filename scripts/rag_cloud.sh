#!/usr/bin/env bash
# Synthetic retrieval evaluation only. No rebuild, restart, production stores or LLM.
set -euo pipefail
set +x
umask 077
cd "$(dirname "$0")/.."
[[ $# -eq 1 ]] || { echo "Usage: bash scripts/rag_cloud.sh --compare|--factorial" >&2; exit 2; }
case "$1" in
    --compare) mode=compare; ceiling=320 ;;
    --factorial) mode=factorial; ceiling=640 ;;
    *) echo "Use --compare or --factorial to opt into paid retrieval calls." >&2; exit 2 ;;
esac
# Only evaluate committed code so the report identifies an exact candidate.
state=$(git status --porcelain -- backend/src/travel evals scripts/rag_cloud.sh)
[[ -z "$state" ]] || { echo "Review uncommitted candidate changes." >&2; exit 2; }
image=$(sudo docker inspect --type container --format '{{.Image}}' travel-agent-api-1)
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
mkdir -p var/evals
out=$(mktemp -d "var/evals/rag-dev.XXXXXXXX")
git rev-parse HEAD > "$out/candidate.commit"
printf '%s\n' "$image" > "$out/runtime.image"
echo "硅基流动合成开发集，最多 $ceiling 次检索 API 请求，可能计费。结果目录 $out"
# Deliver just the active SiliconFlow key via a private pipe, never via argv or a file.
sudo docker exec travel-agent-api-1 python -c '
import os, sys
key = os.getenv("SILICONFLOW_API_KEY", "").strip()
if sys.stdout.isatty() or not key:
    raise SystemExit("SiliconFlow configuration unavailable")
sys.stdout.buffer.write(key.encode())
' | sudo docker run --rm -i --pull=never --read-only \
    --tmpfs /tmp:rw,nosuid,nodev,size=64m --cap-drop ALL --security-opt no-new-privileges \
    --user "$(id -u):$(id -g)" --workdir /app \
    --mount "type=bind,src=$PWD/evals,dst=/app/evals,readonly" \
    --mount "type=bind,src=$PWD/backend/src/travel,dst=/candidate/travel,readonly" \
    --mount "type=bind,src=$PWD/$out,dst=/reports" \
    --env PYTHONPATH=/candidate "$image" python -c '
import os,sys
import travel
if not travel.__file__.startswith("/candidate/travel/"):
    raise SystemExit("Candidate import failed")
os.environ["SILICONFLOW_API_KEY"] = sys.stdin.buffer.read().decode()
from evals.rag import main
raise SystemExit(main())
' --mode "$mode" --report /reports/rag.json | tee "$out/summary.log"
