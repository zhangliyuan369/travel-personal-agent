import io
import subprocess
from types import SimpleNamespace

import pytest

from scripts import configure_cloud as cloud


@pytest.mark.parametrize("case", ["success", "denied", "duplicate", "plan", "pending"])
def test_rotate_qwen(monkeypatch, tmp_path, capsys, case):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "configure_cloud.py"
    monkeypatch.setattr(cloud, "__file__", str(script))
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cloud.sys, "argv", [str(script), "--qwen-only"])
    monkeypatch.setattr(cloud.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    fields = (
        "TRAVEL_MODEL=qwen3.7-flash\n"
        "TRAVEL_MODEL_URL=https://dashscope.aliyuncs.com/compatible-mode/v1\n"
        "JEVMODEL_API_KEY=sk-test-jevmock\n"
        "LANGFUSE_SECRET_KEY=fixture-lf\nTRAVEL_PG_PASSWORD=db\nTRAVEL_TOKEN=token\n"
    )
    original = fields + "TRAVEL_MODEL_KEY=old\n"
    cloud.ENV.write_text(original)
    key = {"duplicate": "sk-test-jevmock", "plan": "sk-sp-test-dummy"}.get(
        case, "sk-test-newvalue"
    )
    monkeypatch.setattr(cloud.getpass, "getpass", lambda _: key)
    source = 'assert sys.argv[1:] == ["--diagnose"]\nassert os.environ["TRAVEL_MODEL_KEY"] == "sk-test-" + "newvalue"\n'
    (scripts / "verify_cloud.py").write_text(source)
    health = b'{"status":"ok","text_extraction":true,"tracing":true}'
    monkeypatch.setattr(cloud.urllib.request, "urlopen", lambda *a, **k: io.BytesIO(health))
    calls = []
    run = subprocess.run

    def simulate(cmd, **kwargs):
        assert key not in " ".join(cmd)
        cmd = cmd[len(cloud.COMPOSE) :]
        calls.append(cmd[0])
        if cmd[-1] == "--diagnose":
            assert cloud.ENV.read_text() == original
            run([cloud.sys.executable, *cmd[-3:]], input=kwargs["input"], check=True)
            return SimpleNamespace(returncode=int(case == "denied"))
        if cmd[0] == "up":
            assert "--no-deps" in cmd and cmd[-1] == "api"
            assert cloud.ENV.read_text() == fields + f"TRAVEL_MODEL_KEY={key}\n"
        if cmd[-1] == "-":
            assert kwargs["stdin"].read() == source.encode()
            return SimpleNamespace(returncode=int(case == "pending"))

    monkeypatch.setattr(cloud.subprocess, "run", simulate)
    if case == "success":
        cloud.main()
    else:
        with pytest.raises(SystemExit) as error:
            cloud.main()
        assert key not in str(error.value)
    if case in {"success", "pending"}:
        assert calls == ["config", "exec", "up", "exec"]
        assert cloud.ENV.stat().st_mode & 0o777 == 0o600
    else:
        assert calls == (["config", "exec"] if case == "denied" else ["config"])
        assert cloud.ENV.read_text() == original
    out = capsys.readouterr()
    assert key not in out.out + out.err


def test_visible_input_retries_and_reports_reason(monkeypatch, capsys):
    key = "sk-" + "x" * 24
    answers = iter(["", '"paste"', "wrong-prefix", "sk-short", key])
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr(cloud.getpass, "getpass", lambda _: pytest.fail("hidden prompt"))
    assert cloud.prompt("test", "sk-", show_input=True) == key
    output = capsys.readouterr().out
    assert all(hint in output for hint in ("未收到输入", "字符", "开头", "长度"))
    assert key not in output
