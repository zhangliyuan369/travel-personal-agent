"""Configure an existing single-host deployment without putting secrets in shell history."""

import getpass
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
import warnings
from pathlib import Path

ENV = Path(".env.cloud")
COMPOSE = [
    "sudo",
    "docker",
    "compose",
    "-p",
    "travel-agent",
    "--env-file",
    str(ENV),
    "-f",
    "compose.yaml",
]


def prompt(label, prefix, *, show_input=False):
    read = input if show_input else getpass.getpass
    mode = "明文显示" if show_input else "输入隐藏"
    while True:
        value = read(f"{label}（粘贴密钥后按回车，{mode}） ").strip()
        if not value:
            print("未收到输入。请在提示出现后粘贴，再按回车。")
        elif not re.fullmatch(r"[A-Za-z0-9_.-]+", value):
            print("含有不支持的字符。请只复制完整密钥，去掉引号、变量名和空格。")
        elif value.startswith("pk-lf-") or (prefix != "sk-lf-" and value.startswith("sk-lf-")):
            print("这是 Langfuse 密钥，请核对平台。")
        elif not value.startswith(prefix):
            expected = " 或 ".join(prefix) if isinstance(prefix, tuple) else prefix
            print(f"当前配置要求 {expected} 开头，请检查平台和复制范围。")
        elif not 15 <= len(value) <= 512:
            print("长度不符合要求。请确认已复制完整密钥。")
        else:
            return value


def save(original, updates):
    lines = [
        line for line in original.splitlines() if line.partition("=")[0].strip() not in updates
    ]
    lines.extend(f"{k}={v}" for k, v in updates.items())
    with tempfile.NamedTemporaryFile(
        mode="w", dir=".", prefix=".env.cloud.", delete=False, encoding="utf-8"
    ) as f:
        name = Path(f.name)
        try:
            f.write("\n".join(lines) + "\n")
            f.flush()
            os.fsync(f.fileno())
            if ENV.read_text(encoding="utf-8") != original:
                raise SystemExit("配置已被其他进程修改，已停止。")
            name.replace(ENV)
        finally:
            if name.exists():
                name.unlink()


def full_config(project_id):
    updates = {
        "TRAVEL_MODEL": "qwen3.7-flash",
        "TRAVEL_MODEL_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "TRAVEL_MODEL_KEY": prompt("1/3 千问", "sk-"),
        "TRAVEL_TRACING": "1",
        "LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com",
        "LANGFUSE_PROJECT_ID": project_id,
        "LANGFUSE_SECRET_KEY": prompt("2/3 Langfuse Secret Key", "sk-lf-"),
        "JEVMODEL_API_KEY": prompt("3/3 JevModel", "sk-"),
    }
    keys = ("TRAVEL_MODEL_KEY", "LANGFUSE_SECRET_KEY", "JEVMODEL_API_KEY")
    if len({updates[k] for k in keys}) != len(keys):
        raise SystemExit("发现重复密钥，未修改配置。")
    return updates


def check_new_key(original):
    fields = {}
    for line in original.splitlines():
        name, sep, value = line.partition("=")
        if sep:
            fields[name.strip()] = value.strip().strip("\"'")
    if (
        fields.get("TRAVEL_MODEL") != "qwen3.7-flash"
        or fields.get("TRAVEL_MODEL_URL") != "https://dashscope.aliyuncs.com/compatible-mode/v1"
    ):
        raise SystemExit("此命令仅用于已配置百炼北京 qwen3.7-flash 的服务。")
    key = prompt("百炼华北2（北京）新通用 API Key", "sk-")
    if key.startswith("sk-sp-") or key in fields.values():
        raise SystemExit("请使用新建的百炼北京通用密钥，未发送请求或修改配置。")
    print("正在验证新密钥，暂不修改配置。", flush=True)
    # Supply the key to the short-lived probe via stdin, never as a process argument.
    source = Path("scripts/verify_cloud.py").read_text(encoding="utf-8")
    prelude = 'import os, sys\nos.environ["TRAVEL_MODEL_KEY"] = sys.stdin.readline().strip()\n'
    probe = subprocess.run(
        COMPOSE + ["exec", "-T", "api", "python", "-c", prelude + source, "--diagnose"],
        check=False,
        input=(key + "\n").encode(),
    )
    if probe.returncode:
        raise SystemExit("新密钥预检未通过，未修改配置或重启容器。")
    return {"TRAVEL_MODEL_KEY": key}


def main():
    os.chdir(str(Path(__file__).resolve().parents[1]))
    if len(sys.argv) != 2 or (
        sys.argv[1] != "--qwen-only"
        and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,127}", sys.argv[1])
    ):
        raise SystemExit(
            "用法：python3 scripts/configure_cloud.py <Langfuse 项目 ID> 或 --qwen-only"
        )
    if not sys.stdin.isatty():
        raise SystemExit("请在交互终端直接执行，不要用管道或多行粘贴传入密钥。")
    if ENV.is_symlink() or not ENV.is_file():
        raise SystemExit("未找到已有的 .env.cloud 配置，请先检查部署目录。")
    warnings.simplefilter("error", getpass.GetPassWarning)
    original = ENV.read_text(encoding="utf-8")
    subprocess.run(COMPOSE + ["config", "--quiet"], check=True)
    rotate = sys.argv[1] == "--qwen-only"
    updates = check_new_key(original) if rotate else full_config(sys.argv[1])
    save(original, updates)
    print("配置已保存，正在更新 API 容器。")
    subprocess.run(
        COMPOSE
        + ["up", "-d", "--no-build", "--no-deps", "--wait", "--wait-timeout", "300", "api"],
        check=True,
    )
    with urllib.request.urlopen("http://127.0.0.1:8000/healthz", timeout=10) as r:
        state = json.load(r)
    fields = ("status", "text_extraction", "tracing")
    print(json.dumps({k: state.get(k) for k in fields}))
    if state.get("status") != "ok" or not all(state.get(k) is True for k in fields[1:]):
        raise SystemExit("应用尚未完全启用，请检查配置。")
    if rotate:
        print("新密钥已保存，正在核验常驻 API 和 Langfuse。", flush=True)
        with Path("scripts/verify_cloud.py").open("rb") as script:
            check = subprocess.run(
                COMPOSE + ["exec", "-T", "api", "python", "-"], check=False, stdin=script
            )
        if check.returncode:
            raise SystemExit("新密钥已保留，完整核验未通过。请查看上方结果。")


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        raise SystemExit("已中止，请在交互终端重新运行。")
    except subprocess.CalledProcessError:
        raise SystemExit("Docker Compose 执行失败，请检查容器状态。")
