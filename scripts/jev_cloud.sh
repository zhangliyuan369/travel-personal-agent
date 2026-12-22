#!/usr/bin/env bash
# Linux cloud shell. Only --live enables calls. The first dev item counts as the pilot.
set -euo pipefail
set +x
umask 077
cd "$(dirname "$0")/.."
case "${1:-}" in
  "") mode=() ;;
  --live) mode=(--live) ;;
  *) echo "Usage: bash scripts/jev_cloud.sh [--live]" >&2; exit 2 ;;
esac
if (( $# > 1 )); then echo "Unexpected arguments" >&2; exit 2; fi
# Keep credentials out of dependency installation.
credential=${JEVMODEL_API_KEY:-}
unset JEVMODEL_API_KEY TYPESAFE_API_KEY
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
uv venv --python 3.12 "$tmp/venv"
py="$tmp/venv/bin/python"
uv pip install --python "$py" -e '.[dev,trace]'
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
    export JEVMODEL_API_KEY="$credential"
fi
unset credential
mkdir -p var/evals
out=$(mktemp -d var/evals/jevmodel.XXXXXXXX)
echo "Reports: $out"
for split in dev test; do
    "$py" -m evals.jev --provider jevmodel --split "$split" "${mode[@]}" --report "$out/$split.json"
done
