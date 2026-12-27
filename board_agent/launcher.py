"""Windows double-click launcher. Verify service identity before opening a browser."""
from __future__ import annotations

import argparse
import http.client
import importlib.util
import json
import socket
import subprocess
import sys
import time
import webbrowser

from . import __version__
from ._console import configure_console

APP = "jlceda-board-agent"
PORT = 8765
HOST = "127.0.0.1"


def capabilities():
    """Only publish feature flags. Never expose local paths, account or model settings."""
    pillow = importlib.util.find_spec("PIL") is not None
    return {"service": APP, "version": __version__, "offline": True,
            "photos": pillow, "pdf": pillow and importlib.util.find_spec("pymupdf") is not None}


def probe(port):
    """Classify a listener as ready, busy, incompatible or absent. No proxy/redirects."""
    # Windows may take >2 seconds to refuse a connection to an unused port.
    # Binding a temporary socket distinguishes it from a slow/unrelated listener.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as check:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                check.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            check.bind((HOST, port))
            return "absent"
    except OSError:
        pass
    conn = http.client.HTTPConnection(HOST, port, timeout=0.8)
    try:
        try:
            conn.connect()
        except ConnectionRefusedError:
            return "absent"
        conn.request("GET", "/api/health", headers={"Connection": "close"})
        response = conn.getresponse()
        if response.status != 200:
            return "busy"
        data = json.loads(response.read(2048).decode("utf-8"))
        if not isinstance(data, dict) or data.get("service") != APP:
            return "busy"
        return "ready" if data.get("version") == __version__ else "incompatible"
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        return "busy"
    finally:
        conn.close()


def main(argv=None):
    configure_console()
    parser = argparse.ArgumentParser(description="启动本机 Board Agent 诊断台")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--check", action="store_true", help="检查本机功能和端口状态后退出")
    parser.add_argument("--no-browser", action="store_true", help="不打开浏览器")
    parser.add_argument("--background", action="store_true", help="Windows 后台运行")
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error("端口应为 1 至 65535 之间的整数")
    port, url = args.port, f"http://{HOST}:{args.port}/"
    status = probe(port)
    if args.check:
        print(json.dumps({**capabilities(), "port": port, "listener": status}, ensure_ascii=False))
        return 0 if status in {"ready", "absent"} else 1
    if status in {"busy", "incompatible"}:
        owner = "其他服务" if status == "busy" else "其他版本的 Board Agent"
        alternate = 8766 if port != 8766 else 8767
        print(f"端口 {port} 已被{owner}占用。请关闭原服务，或使用独立端口启动。", file=sys.stderr)
        print(f"python -X utf8 -m board_agent.web --port {alternate} --open", file=sys.stderr)
        return 1
    if status == "absent":
        if not capabilities()["pdf"]:
            print("板照或 PDF 依赖未齐。工程、波形、固件与模拟案例仍可正常使用。")
        if not args.background:
            from .web import main as serve
            return serve(["--port", str(port)] + ([] if args.no_browser else ["--open"]))
        command = [sys.executable, "-B", "-X", "utf8", "-m", "board_agent.web", "--port", str(port)]
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except OSError as exc:
            print(f"无法启动本机服务。{exc}", file=sys.stderr)
            return 1
        deadline = time.monotonic() + 15
        while process.poll() is None and time.monotonic() < deadline:
            if probe(port) == "ready":
                print(f"已启动 Board Agent {__version__}（PID {process.pid}）")
                break
            time.sleep(.2)
        else:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            print("服务未就绪。请在项目目录运行以下命令查看启动错误。", file=sys.stderr)
            print(f"python -X utf8 -m board_agent.web --port {port}", file=sys.stderr)
            return 1
    print(url)
    if not args.no_browser and not webbrowser.open(url):
        print("未能打开浏览器，请复制上方地址。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
