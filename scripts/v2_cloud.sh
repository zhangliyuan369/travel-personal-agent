#!/usr/bin/env bash
# V2 development by default, explicit --holdout for the frozen test split. No production database, Jev or tracing credentials.
set -euo pipefail
set +x
umask 077
cd "$(dirname "$0")/.."
candidate=()
if [[ ${1:-} == --candidate ]]; then
    [[ -f backend/src/travel/intents.py ]] || exit 2
    candidate=(--mount "type=bind,src=$PWD/backend/src/travel,dst=/candidate/travel,readonly" --env PYTHONPATH=/candidate)
    shift
    echo "Evaluating local candidate $(git rev-parse --short HEAD) without redeploying"
fi
before=
selection=
split=dev
count=300
if [[ ${1:-} == --holdout ]]; then
    if (( ${#candidate[@]} == 0 )); then
        echo "Use --candidate --holdout to evaluate the checked-out code." >&2
        exit 2
    fi
    split=test
    count=150
    shift
elif [[ ${1:-} == --stability && $# -ge 2 ]]; then
    selection=$(python3 scripts/v2_review.py "$2" --select-failures)
    shift 2
elif [[ ${1:-} == --before && $# -ge 2 ]]; then
    before=$2
    python3 scripts/v2_review.py "$before" > /dev/null
    shift 2
fi
if (( $# > 1 )) || [[ ${1:-} != "" && ${1:-} != --llm ]]; then
    echo "Usage: bash scripts/v2_cloud.sh [--candidate] [--before DEV_REPORT | --stability DEV_REPORT | --holdout] [--llm]" >&2
    exit 2
fi
image=$(sudo docker inspect --type container --format '{{.Image}}' travel-agent-api-1)
[[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || exit 2
network=(--network none)
args=()
key=
if [[ ${1:-} == --llm ]]; then
    [[ -r .env.cloud && ! -L .env.cloud ]] || exit 2
    model=
    url=
    while IFS= read -r line; do
        case "$line" in
          TRAVEL_MODEL=*) model=${line#*=} ;;
          TRAVEL_MODEL_URL=*) url=${line#*=} ;;
          TRAVEL_MODEL_KEY=*) key=${line#*=} ;;
        esac
    done < .env.cloud
    unset line
    if [[ "$model" != qwen3.7-flash || "$url" != https://dashscope.aliyuncs.com/compatible-mode/v1 || ! "$key" =~ ^sk-[a-zA-Z0-9_.-]+$ ]]; then
        echo "Expected the Beijing Qwen setup from configure_cloud.py" >&2
        exit 2
    fi
    network=()
    args=(--llm)
fi
mkdir -p var/evals
out=$(mktemp -d "var/evals/v2-$split.XXXXXXXX")
report="$out/$split.json"
if (( ${#candidate[@]} > 0 )); then
    git rev-parse HEAD > "$out/candidate.commit"
    git status --porcelain -- backend/src/travel evals scripts/v2_cloud.sh > "$out/candidate.status"
    if [[ "$split" == test && -s "$out/candidate.status" ]]; then
        echo "Candidate differs from HEAD. Review changes before the holdout run." >&2
        exit 2
    fi
fi
printf '%s\n' "$image" > "$out/runtime.image"
if [[ -n "$selection" ]]; then
    printf '%s\n' "$selection" > "$out/selection.json"
    args+=(--stability)
    echo "V2 dev: 3 runs per selected failure. Report: $out/stability.json"
else
    echo "V2 $split: $count scenarios. Report: $report"
fi
status=0
printf '%s\n' "$key" | sudo docker run --rm -i --pull=never "${network[@]}" "${candidate[@]}" \
    --read-only --tmpfs /tmp:rw,nosuid,nodev,size=128m \
    --user "$(id -u):$(id -g)" --cap-drop ALL --security-opt no-new-privileges \
    --mount "type=bind,src=$PWD/evals,dst=/app/evals,readonly" \
    --mount "type=bind,src=$PWD/$out,dst=/reports" \
    --workdir /app "$image" python -c '
import os, sys
from evals.e2e import main
if os.getenv("PYTHONPATH")=="/candidate":
    import travel.intents
    if not travel.intents.__file__.startswith("/candidate/travel/"):
        raise SystemExit("Candidate import failed")
if "--llm" in sys.argv:
    os.environ.update(TRAVEL_MODEL="qwen3.7-flash", TRAVEL_MODEL_KEY=sys.stdin.readline().strip(),
                      TRAVEL_MODEL_URL="https://dashscope.aliyuncs.com/compatible-mode/v1")
if "--stability" in sys.argv:
    from pathlib import Path
    from evals.v2_stability import main as check_stability
    raise SystemExit(check_stability(Path("/reports"), use_model="--llm" in sys.argv))
raise SystemExit(main())
' --suite v2 --split "$split" --workers 2 "${args[@]}" --report "/reports/$split.json" > "$out/summary.log" || status=$?
unset key
if [[ -n "$selection" && -s "$out/stability.json" ]]; then
    cat "$out/stability.json"
    echo
elif [[ -s "$report" ]]; then
    python3 - "$report" "$split" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as stream:
    data = json.load(stream)
with open("evals/data/v2/manifest.json", encoding="utf-8") as stream:
    expected = json.load(stream)[sys.argv[2]]
summary = data["summary"]
if (data["suite"] != expected["version"] + "-" + sys.argv[2]
        or data["dataset"]["sha256"] != expected["sha256"]
        or summary["scenarios"] != expected["scenarios"]
        or len({c["name"] for c in data["cases"]}) != expected["scenarios"]):
    raise SystemExit("Unexpected suite or incomplete report")
print("Dataset:", data["suite"], data["dataset"]["sha256"])
print(json.dumps({key:summary[key] for key in (
    "passed","scenarios","turns","task_pass_at_1","groups","failure_counts","model_calls",
    "model_turns","repairs","repair_accepted","request_ms","model_request_ms","estimated_cost_cny"
)},indent=2))
PY
    if [[ -n "$before" ]]; then
        python3 scripts/v2_review.py "$report" --before "$before"
    fi
else
    echo "Evaluation did not produce a report" >&2
    exit 2
fi
exit "$status"
