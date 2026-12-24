#!/usr/bin/env bash
# Synthetic retrieval evaluation only. No rebuild, restart, production stores or LLM.
set -euo pipefail
set +x
umask 077
cd "$(dirname "$0")/.."
usage() { echo "Usage: bash scripts/rag_cloud.sh --compare|--factorial [--resume var/evals/rag-dev.XXXXXXXX]" >&2; exit 2; }
[[ $# -eq 1 || $# -eq 3 ]] || usage
case "$1" in
    --compare) mode=compare; ceiling=320 ;;
    --factorial) mode=factorial; ceiling=640 ;;
    *) usage ;;
esac
if [[ $# -eq 3 ]]; then
    [[ $2 == --resume && $3 =~ ^var/evals/rag-dev\.[A-Za-z0-9]{8}$ ]] || usage
    [[ -d $3 && ! -L $3 && -f $3/checkpoint.json && ! -L $3/checkpoint.json ]] || {
        echo "该目录没有可用的逐题检查点，旧版报告无法续跑。" >&2; exit 2;
    }
fi
# Only evaluate committed code so the report identifies an exact candidate.
state=$(git status --porcelain -- backend/src/travel evals scripts/rag_cloud.sh)
[[ -z "$state" ]] || { echo "Review uncommitted candidate changes." >&2; exit 2; }
revision=$(git rev-parse HEAD)
image=$(sudo docker inspect --type container --format '{{.Image}}' travel-agent-api-1)
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
mkdir -p var/evals
args=(--mode "$mode" --checkpoint /reports/checkpoint.json)
if [[ $# -eq 1 ]]; then
    out=$(mktemp -d "var/evals/rag-dev.XXXXXXXX")
    printf '%s\n' "$revision" > "$out/candidate.commit"
    printf '%s\n' "$image" > "$out/runtime.image"
    printf '%s\n' "$mode" > "$out/mode"
    dest="$out"
    report=/reports/rag.json
else
    out=$3
    [[ $(<"$out/candidate.commit") == "$revision" && $(<"$out/runtime.image") == "$image" && $(<"$out/mode") == "$mode" ]] || {
        echo "提交、镜像或评测模式与首次执行不一致，停止续跑。" >&2; exit 2;
    }
    dest=$(mktemp -d "$out/resume.XXXXXXXX")
    report="/reports/${dest##*/}/rag.json"
    args+=(--resume)
fi
echo "硅基流动合成开发集，整次实验含重试累计上限 $ceiling 次请求，可能计费。结果目录 $dest"
echo "如中断，待限流解除后可续跑。命令为 bash scripts/rag_cloud.sh --$mode --resume $out"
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
import fcntl,os,sys
import travel
if not travel.__file__.startswith("/candidate/travel/"):
    raise SystemExit("Candidate import failed")
lock = os.open("/reports", os.O_RDONLY | os.O_DIRECTORY)
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    raise SystemExit("Evaluation already running for this checkpoint.")
os.environ["SILICONFLOW_API_KEY"] = sys.stdin.buffer.read().decode()
from evals.rag import main
raise SystemExit(main())
' --report "$report" "${args[@]}" | tee "$dest/summary.log"
