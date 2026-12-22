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


def prompt(label, prefix):
    while True:
        value = getpass.getpass(label + "（粘贴密钥后按回车，输入隐藏） ").strip()
        if (
            value.startswith(prefix)
            and (prefix == "sk-lf-" or not value.startswith("sk-lf-"))
            and re.fullmatch(r"[A-Za-z0-9_.-]{15,512}", value)
        ):
            return value
        print("为空或格式不符。请只粘贴密钥，不含引号或变量名。")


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


def main():
    os.chdir(str(Path(__file__).resolve().parents[1]))
    if len(sys.argv) != 2 or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sys.argv[1]):
        raise SystemExit("用法：python3 scripts/configure_cloud.py <Langfuse 项目 ID>")
    if not sys.stdin.isatty():
        raise SystemExit("请在交互终端直接执行，不要用管道或多行粘贴传入密钥。")
    if ENV.is_symlink() or not ENV.is_file():
        raise SystemExit("未找到已有的 .env.cloud 配置，请先检查部署目录。")
    warnings.simplefilter("error", getpass.GetPassWarning)
    original = ENV.read_text(encoding="utf-8")
    subprocess.run(COMPOSE + ["config", "--quiet"], check=True)
    updates = {
        "TRAVEL_MODEL": "qwen3.7-flash",
        "TRAVEL_MODEL_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "TRAVEL_MODEL_KEY": prompt("1/3 千问", "sk-"),
        "TRAVEL_TRACING": "1",
        "LANGFUSE_BASE_URL": "https://us.cloud.langfuse.com",
        "LANGFUSE_PROJECT_ID": sys.argv[1],
        "LANGFUSE_SECRET_KEY": prompt("2/3 Langfuse Secret Key", "sk-lf-"),
        "JEVMODEL_API_KEY": prompt("3/3 JevModel", "sk-"),
    }
    keys = ("TRAVEL_MODEL_KEY", "LANGFUSE_SECRET_KEY", "JEVMODEL_API_KEY")
    if len({updates[k] for k in keys}) != len(keys):
        raise SystemExit("发现重复密钥，未修改配置。")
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


if __name__ == "__main__":
    try:
        main()
    except (EOFError, KeyboardInterrupt, getpass.GetPassWarning):
        raise SystemExit("已中止，请在交互终端重新运行。")
    except subprocess.CalledProcessError:
        raise SystemExit("Docker Compose 执行失败，请检查容器状态。")
