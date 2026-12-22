"""Exercise the cloud wrapper with synthetic summary data, no evaluation or network."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which("bash"), reason="Linux cloud wrapper")
def test_explicit_holdout_is_separate_from_development(tmp_path):
    root = Path(__file__).resolve().parents[1]
    for path in ("scripts/v2_cloud.sh", "evals/data/v2/manifest.json"):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(root / path, target)
    package = tmp_path / "backend/src/travel"
    package.mkdir(parents=True)
    (package / "intents.py").touch()
    (tmp_path / "git").write_text(
        "#!/bin/bash\nif [[ $1 == rev-parse ]]; then echo fixture; fi\n"
    )
    (tmp_path / "sudo").write_text(
        """#!/bin/bash
set -eu
[[ $1 == docker ]]
if [[ $2 == inspect ]]; then printf 'sha256:%064d\\n' 0; exit; fi
[[ $2 == run && "$*" == *"--network none"* ]]
while (( $# )); do
  case $1 in
    *dst=/reports) out=${1#type=bind,src=}; out=${out%,dst=/reports} ;;
    --split) split=$2 ;;
    --report) file=$2 ;;
    --llm) exit 3 ;;
  esac
  shift
done
[[ "$file" == "/reports/$split.json" ]]
cp "$split.fixture" "$out/$split.json"
"""
    )
    for name in ("git", "sudo"):
        (tmp_path / name).chmod(0o700)
    manifest = json.loads((tmp_path / "evals/data/v2/manifest.json").read_bytes())
    for split, spec in manifest.items():
        summary = dict.fromkeys(
            [
                "passed",
                "turns",
                "task_pass_at_1",
                "groups",
                "failure_counts",
                "model_calls",
                "model_turns",
                "repairs",
                "repair_accepted",
                "request_ms",
                "model_request_ms",
                "estimated_cost_cny",
            ],
            0,
        )
        summary["scenarios"] = spec["scenarios"]
        fixture = {
            "dataset": spec,
            "suite": spec["version"] + "-" + split,
            "summary": summary,
            "cases": [{"name": str(i)} for i in range(spec["scenarios"])],
        }
        (tmp_path / f"{split}.fixture").write_text(json.dumps(fixture))

    def run(*args):
        return subprocess.run(
            ["bash", "scripts/v2_cloud.sh", *args],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            text=True,
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        )

    assert run("--holdout").returncode == 2
    assert run("--candidate", "--holdout", "--stability", "unused").returncode == 2
    for split, args in (("dev", []), ("test", ["--holdout"])):
        result = run("--candidate", *args)
        assert result.returncode == 0, result.stderr
        assert manifest[split]["sha256"] in result.stdout
        assert len(list(tmp_path.glob(f"var/evals/v2-{split}.*/{split}.json"))) == 1
    shutil.copy(tmp_path / "dev.fixture", tmp_path / "test.fixture")
    assert run("--candidate", "--holdout").returncode != 0
