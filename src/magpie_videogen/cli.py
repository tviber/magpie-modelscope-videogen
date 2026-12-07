"""命令行入口：启动本地服务、环境自检（doctor）与快速初始化（init）。

默认无参数直接启动 HTTP 服务，保留历史 `magpie-wan-service` 兼容别名及
`--bind-accounts` 参数完全兼容；额外提供 `doctor` 和 `init` 子命令降低新手上手门槛。
"""

from __future__ import annotations

import argparse
import os
import shlex
import shutil
import signal
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from . import __version__
from .browser import _browser_executable
from .http_api import make_handler
from .validation import default_data_dir, env_value, parse_accounts, parse_media_roots


def _configure_stdio():
    """确保中文帮助与自检信息在 Windows 等非 UTF-8 控制台上也能输出。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass


def run_doctor(stream=None):
    """检查本机依赖（Python、Chrome、ffprobe、输入目录与数据目录），返回退出码。"""
    out = stream or sys.stdout
    ok = True

    def report(passed, label, detail):
        nonlocal ok
        if not passed:
            ok = False
        mark = "OK  " if passed else "MISS"
        print(f"[{mark}] {label}: {detail}", file=out)

    py_ok = sys.version_info >= (3, 11)
    report(py_ok, "Python >= 3.11", f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}")

    chrome = _browser_executable()
    report(chrome is not None, "Chrome / Chromium", str(chrome) if chrome else "未找到，请安装 Google Chrome 或 Chromium")

    ffprobe = shutil.which("ffprobe")
    report(ffprobe is not None, "ffprobe (FFmpeg)", ffprobe or "未找到，请安装 FFmpeg（macOS: brew install ffmpeg）")

    try:
        import playwright  # noqa: F401
        pw_ok, pw_detail = True, "已安装"
    except ImportError:
        pw_ok, pw_detail = False, "未安装，请运行 pip install -e ."
    report(pw_ok, "playwright", pw_detail)

    media_env = env_value("VIDEOGEN_MEDIA_ROOTS")
    if media_env:
        try:
            roots = parse_media_roots(media_env)
            report(True, "VIDEOGEN_MEDIA_ROOTS", ", ".join(str(r) for r in roots))
        except Exception as exc:
            report(False, "VIDEOGEN_MEDIA_ROOTS", str(exc))
    else:
        default_inputs = Path.home() / "videogen-inputs"
        print(f"[INFO] VIDEOGEN_MEDIA_ROOTS: 未设置（运行 `magpie-videogen-service init` 可自动创建 {default_inputs} 并生成启动命令）", file=out)

    data_dir = default_data_dir()
    profiles_dir = data_dir / "browser-profiles"
    profile_count = len([p for p in profiles_dir.iterdir() if p.is_dir()]) if profiles_dir.is_dir() else 0
    print(f"[INFO] 数据目录: {data_dir}（已保存托管账号目录: {profile_count}）", file=out)

    return 0 if ok else 1


def _media_root_environment(target, *, powershell=None):
    if powershell is None:
        powershell = os.name == "nt"
    if powershell:
        return "$env:VIDEOGEN_MEDIA_ROOTS = '" + str(target).replace("'", "''") + "'"
    return f"VIDEOGEN_MEDIA_ROOTS={shlex.quote(str(target))}"


def run_init(media_dir=None, stream=None):
    """创建默认输入帧目录并打印可直接复制的启动命令。"""
    out = stream or sys.stdout
    target = Path(media_dir).expanduser().resolve() if media_dir else (Path.home() / "videogen-inputs")
    target.mkdir(parents=True, exist_ok=True)
    print(f"已就绪输入帧目录: {target}", file=out)
    print("", file=out)
    print("启动本地视频服务（复制运行即可）：", file=out)
    print(f"  {_media_root_environment(target)}", file=out)
    print("  magpie-videogen-service", file=out)
    print("", file=out)
    print("启动后，在 Magpie 的供应商页面点击「登录新账号」完成魔搭登录即可使用。", file=out)
    return 0


def main(argv=None):
    _configure_stdio()
    from .service import VideoGenService

    parser = argparse.ArgumentParser(
        prog="magpie-videogen-service",
        description=f"ModelScope VideoGen 本地视频服务 (v{__version__})",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=("serve", "doctor", "init"),
        default="serve",
        help="serve: 启动服务（默认）；doctor: 检查本机依赖；init: 创建默认输入目录并输出启动命令",
    )
    parser.add_argument(
        "--bind-accounts",
        action="store_true",
        help="一次性将旧数据库队列绑定到当前已登录的魔搭账号后退出",
    )
    parser.add_argument(
        "--media-dir",
        help="配合 init 使用：指定要创建的输入帧目录（默认 ~/videogen-inputs）",
    )
    args = parser.parse_args(argv)

    if args.command == "doctor":
        raise SystemExit(run_doctor())
    if args.command == "init":
        raise SystemExit(run_init(args.media_dir))

    host = env_value("VIDEOGEN_SERVICE_HOST", "127.0.0.1")
    port = int(env_value("VIDEOGEN_SERVICE_PORT", "8765"))
    token = env_value("VIDEOGEN_SERVICE_TOKEN") or None
    if host not in ("127.0.0.1", "localhost"):
        raise SystemExit("VideoGen service accepts local file paths and must bind to loopback")
    roots = parse_media_roots()
    service = VideoGenService(
        data_dir=default_data_dir(),
        accounts=parse_accounts(),
        media_roots=roots,
        poll_seconds=int(env_value("VIDEOGEN_SERVICE_POLL_SECONDS", "15")),
    )
    if args.bind_accounts:
        try:
            service.bind_accounts()
            print("Configured account identities are bound.", flush=True)
        finally:
            service.stop()
        return
    httpd = ThreadingHTTPServer((host, port), make_handler(service, token))
    httpd.daemon_threads = True
    service.start()
    print(f"VideoGen service listening on http://{host}:{port} (accounts: {len(service.accounts)})", flush=True)

    def shutdown(_signum, _frame):
        threading.Thread(target=httpd.shutdown, daemon=True).start()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    try:
        httpd.serve_forever(poll_interval=0.5)
    finally:
        service.stop()
        httpd.server_close()
