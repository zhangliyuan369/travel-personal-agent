#!/usr/bin/env bash
# Only --live enables calls. The first dev item counts as the pilot.
set -euo pipefail
set +x
umask 077
cd "$(dirname "$0")/.."
runner=uv
if [[ ${1:-} == --docker ]]; then runner=docker; shift; fi
case "${1:-}" in
  "") mode=() ;;
  --live) mode=(--live) ;;
  *) echo "Usage: bash scripts/jev_cloud.sh [--docker] [--live]" >&2; exit 2 ;;
esac
if (( $# > 1 )); then echo "Unexpected arguments" >&2; exit 2; fi
credential=
if (( ${#mode[@]} )); then credential=${JEVMODEL_API_KEY:-}; fi
unset JEVMODEL_API_KEY TYPESAFE_API_KEY
if [[ $runner == docker ]]; then
    image=$(sudo docker inspect --type container --format '{{.Image}}' travel-agent-api-1)
    [[ $image =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Missing API image" >&2; exit 2; }
else
    tmp=$(mktemp -d)
    trap 'rm -rf -- "$tmp"' EXIT
    uv venv --python 3.12 "$tmp/venv"
    py="$tmp/venv/bin/python"
    uv pip install --python "$py" -e '.[dev,trace]'
fi
if (( ${#mode[@]} )); then
    if [[ -z "$credential" && -r .env.cloud && ! -L .env.cloud ]]; then
        while IFS= read -r line; do
            if [[ "$line" =~ ^JEVMODEL_API_KEY=(sk-[a-zA-Z0-9_.-]+)$ ]]; then
                credential=${BASH_REMATCH[1]}
            fi
        done < .env.cloud
        unset line
    fi
    if [[ -z "$credential" && -t 0 ]]; then
        read -r -s -p 'JEVMODEL_API_KEY (hidden): ' credential
        printf '\n'
    fi
    [[ -n "$credential" ]] || { echo "Missing JEVMODEL_API_KEY" >&2; exit 2; }
fi
mkdir -p var/evals
out=$(mktemp -d var/evals/jevmodel.XXXXXXXX)
echo "Reports: $out"
for split in dev test; do
    echo "JevModel: $split"
    args=(--provider jevmodel --split "$split" "${mode[@]}" --progress)
    if [[ $runner == docker ]]; then
        # No application volumes, Compose environment, or credentials in docker inspect.
        printf '%s\n' "$credential" | sudo docker run --rm -i --pull=never \
            --read-only --tmpfs /tmp:rw,nosuid,nodev,size=128m \
            --user "$(id -u):$(id -g)" --cap-drop ALL --security-opt no-new-privileges \
            --mount "type=bind,src=$PWD/evals,dst=/app/evals,readonly" \
            --mount "type=bind,src=$PWD/$out,dst=/reports" \
            --workdir /app "$image" python -c '
import os, sys
from evals.jev import main
if "--live" in sys.argv:
    os.environ["JEVMODEL_API_KEY"] = sys.stdin.readline().strip()
raise SystemExit(main())
' "${args[@]}" --report "/reports/$split.json"
    else
        JEVMODEL_API_KEY="$credential" "$py" -m evals.jev "${args[@]}" --report "$out/$split.json"
    fi
done
