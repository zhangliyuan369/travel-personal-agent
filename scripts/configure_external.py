"""Verify selected external services in a disposable container before saving keys."""

import argparse
import getpass
import json
import os
import re
import subprocess
import sys
import warnings
from functools import partial
from pathlib import Path

if __package__:
    from .configure_cloud import ENV, prompt, save
else:
    from configure_cloud import ENV, prompt, save


QWEATHER_HOST = re.compile(r"(?:[a-z0-9-]+\.)+qweatherapi\.com")


def read_host():
    while True:
        host = input("和风天气 API Host（仅域名，以 .qweatherapi.com 结尾） ").strip().lower()
        if QWEATHER_HOST.fullmatch(host):
            return host
        print("域名格式不符。请从和风控制台复制 API Host，密钥在下一步输入。")


def check_values(original, updates):
    occupied = set()
    for line in original.splitlines():
        name, _, value = line.partition("=")
        name = name.strip()
        if name.endswith(("_KEY", "_TOKEN", "_PASSWORD")) and name not in updates:
            occupied.add(value.strip().strip("\"'"))
    keys = [k for name, k in updates.items() if name.endswith("_KEY")]
    if len(keys) != len(set(keys)) or occupied.intersection(keys):
        raise SystemExit("不能在不同平台复用相同的密钥。")
    for field in ("AMAP_WEB_KEY", "QWEATHER_API_KEY"):
        if updates.get(field, "").startswith(("sk-", "tvly-", "pk-")):
            raise SystemExit("检测到其他平台的密钥格式，请核对输入顺序。")
    if "QWEATHER_HOST" in updates and not QWEATHER_HOST.fullmatch(updates["QWEATHER_HOST"]):
        raise SystemExit("请填写和风控制台分配的 *.qweatherapi.com 域名。")


def deployed_image():
    image = subprocess.check_output(
        [
            "sudo",
            "docker",
            "inspect",
            "--type",
            "container",
            "--format",
            "{{.Image}}",
            "travel-agent-api-1",
        ],
        # The host can run Python 3.6 even though the API container runs 3.12.
        universal_newlines=True,
    ).strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise SystemExit("未找到部署镜像。")
    return image


def probe(image, updates):
    cmd = [
        "sudo",
        "docker",
        "run",
        "--rm",
        "-i",
        "--pull=never",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,size=64m",
        "--mount",
        f"type=bind,src={Path.cwd()}/backend/src/travel,dst=/candidate/travel,readonly",
        "-e",
        "PYTHONPATH=/candidate",
        image,
        "python",
        "-m",
        "travel.probe",
        "--stdin",
    ]
    subprocess.run(cmd, input=json.dumps(updates).encode(), check=True, timeout=90)


def save_passed(image, original, updates):
    """Probe independently. Never replace a failing provider's previous settings."""
    groups = (
        ("siliconflow", ("SILICONFLOW_API_KEY", "TRAVEL_RAG_PROFILE")),
        ("amap", ("AMAP_WEB_KEY",)),
        ("qweather", ("QWEATHER_API_KEY", "QWEATHER_HOST")),
        ("tavily", ("TAVILY_API_KEY",)),
    )
    failed = []
    passed = []
    verified = {}
    selected = [
        (name, {k: updates[k] for k in fields})
        for name, fields in groups
        if fields[0] in updates
    ]
    # A different provider's old credential may stay active on partial failure.
    for _, subset in selected:
        check_values(original, subset)
    for name, subset in selected:
        try:
            probe(image, subset)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, subprocess.TimeoutExpired):
                print(name, "预检超时")
            elif exc.returncode != 1:
                print(name, "容器退出码", exc.returncode)
            failed.append(name)
            continue
        passed.append(name)
        verified.update(subset)
    if verified:
        save(original, verified)
        print("已保存通过项", ", ".join(passed), "。常驻服务未重启。", flush=True)
    if failed:
        flags = " ".join("--" + name for name in failed)
        if "siliconflow" in failed:
            flags += " --profile " + updates["TRAVEL_RAG_PROFILE"]
        raise SystemExit(
            "未通过项保留原配置。仅重试这些平台可运行\npython3 scripts/configure_external.py "
            + flags
            + " --save-passed"
        )


def amap_weather(image, original, persist):
    values = [
        line.partition("=")[2].strip().strip("\"'")
        for line in original.splitlines()
        if line.partition("=")[0].strip() == "AMAP_WEB_KEY"
    ]
    if len(values) != 1 or not re.fullmatch(r"[A-Za-z0-9]{15,512}", values[0]):
        raise SystemExit("请先用 --amap --save 保存唯一有效的高德 Web 服务密钥。")
    provider = {"TRAVEL_WEATHER_PROVIDER": "amap"}
    settings = dict(provider, AMAP_WEB_KEY=values[0])
    check_values(original, settings)
    print("使用已保存的高德密钥检查杭州城市定位、实况和预报，可能计费。", flush=True)
    probe(image, settings)
    if persist:
        save(original, provider)
        print("已保存高德天气配置。常驻服务未重启。")
    else:
        print("验证通过，未保存配置。")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    saving = parser.add_mutually_exclusive_group()
    saving.add_argument(
        "--save-passed",
        action="store_true",
        help="按平台独立预检并保存通过项，失败项保持原配置",
    )
    saving.add_argument(
        "--save", action="store_true", help="通过后保存到 .env.cloud，不重启服务"
    )
    parser.add_argument(
        "--show-input", action="store_true", help="在当前终端明文显示输入的密钥"
    )
    parser.add_argument(
        "--amap-weather", action="store_true", help="单独验证高德天气，复用已保存的高德密钥"
    )
    for name in ("siliconflow", "amap", "qweather", "tavily"):
        parser.add_argument("--" + name, action="store_true")
    parser.add_argument(
        "--profile",
        choices=("bge", "qwen3"),
        help="硅基流动模型组合，默认 bge，qwen3 可能额外计费",
    )
    args = parser.parse_args()
    if args.amap_weather and any(
        [
            args.amap,
            args.siliconflow,
            args.qweather,
            args.tavily,
            args.save_passed,
            args.show_input,
        ]
    ):
        parser.error("--amap-weather 请单独使用，可加 --save 保存。")
    if args.profile and not args.siliconflow:
        parser.error("--profile requires --siliconflow")
    os.chdir(Path(__file__).resolve().parents[1])
    if not sys.stdin.isatty() or ENV.is_symlink() or not ENV.is_file():
        raise SystemExit("请在已有 .env.cloud 的部署目录中使用交互终端。")
    warnings.simplefilter("error", getpass.GetPassWarning)
    original = ENV.read_text(encoding="utf8")
    try:
        image = deployed_image()
    except (OSError, subprocess.SubprocessError):
        raise SystemExit("无法检查 travel-agent-api-1，请检查 Docker 和 sudo 权限。") from None
    print("已找到 API 镜像。")
    if args.amap_weather:
        return amap_weather(image, original, args.save)
    default = not any([args.siliconflow, args.amap, args.qweather, args.tavily])
    updates = {}
    print("使用合成样例发起真实 API 请求，可能计费。")
    if args.save_passed:
        print("各平台独立验证，仅保存通过项。")
    elif args.save:
        print("所选平台全部通过后才保存。")
    if args.show_input:
        print("注意：密钥会显示在终端和回滚记录中，请勿共享屏幕或发送输入区域截图。")
    read_key = partial(prompt, show_input=True) if args.show_input else prompt
    if default or args.siliconflow:
        updates["TRAVEL_RAG_PROFILE"] = args.profile or "bge"
        updates["SILICONFLOW_API_KEY"] = read_key("硅基流动中国站 API Key", ("pk-", "sk-"))
    if default or args.amap:
        updates["AMAP_WEB_KEY"] = read_key("高德 Web 服务 Key", "")
    if args.qweather:
        updates["QWEATHER_HOST"] = read_host()
        updates["QWEATHER_API_KEY"] = read_key("和风天气 API Key", "")
    if args.tavily:
        updates["TAVILY_API_KEY"] = read_key("Tavily API Key", "tvly-")
    check_values(original, updates)
    print("===== 预检结果（请只复制本行及以下内容） =====", flush=True)
    if args.save_passed:
        save_passed(image, original, updates)
        return
    probe(image, updates)
    if args.save:
        save(original, updates)
        print("验证通过，已保存配置。常驻服务未重启。")
    else:
        print("验证通过，未保存配置。")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError:
        raise SystemExit("预检失败，本次未写入配置。请查看上方失败阶段。") from None
    except subprocess.TimeoutExpired:
        raise SystemExit("预检超时，本次未写入配置。") from None
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("已取消输入。") from None
    except (
        OSError,
        getpass.GetPassWarning,
        subprocess.SubprocessError,
    ):
        raise SystemExit("操作未完成，请检查终端、文件权限及 Docker 状态。") from None
