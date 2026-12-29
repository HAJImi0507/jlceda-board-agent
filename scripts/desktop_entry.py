"""Entry point for the local Windows folder build."""
import multiprocessing
import os
from pathlib import Path
import sys


def desktop_main():
    from board_agent import __version__
    from board_agent._console import configure_console
    configure_console()
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    if getattr(sys, "frozen", False):
        root = Path(os.getenv("LOCALAPPDATA") or Path.home()) / "BoardAgent"
        os.environ.setdefault("BOARD_AGENT_SESSIONS", str(root / "sessions"))
    if "--demo" in sys.argv:
        from board_agent.__main__ import main
        return main() or 0
    if sys.argv[1:2] == ["--mcp"]:
        from board_agent.mcp_server import main
        del sys.argv[1]
        return main() or 0
    if sys.argv[1:2] == ["--blind"]:
        from board_agent.blind import main
        return main(sys.argv[2:])
    if "--self-test" in sys.argv:
        from board_agent.samples import replay, STAGES
        count = 0
        for key in STAGES:
            rounds = replay(key)
            count += len(rounds)
            print(key, len(rounds), rounds[-1]["report"]["diagnostic"]["title"])
        print(f"Board Agent {__version__} · {len(STAGES)} 个模拟案例，{count} 轮离线复算完成。")
        return 0
    if "--background" in sys.argv:
        print("便携版直接运行即可，关闭窗口可停止服务。", file=sys.stderr)
        return 1
    if len(sys.argv) == 1:
        print(f"Board Agent {__version__} · 首板故障联合诊断")
        print("浏览器打开后请保留本窗口，关闭窗口可停止本次启动的服务。")
        print("诊断记录目录", os.environ.get("BOARD_AGENT_SESSIONS", ".board_agent_sessions"))
    from board_agent.launcher import main
    return main()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        result = desktop_main()
    except Exception as error:
        print(f"运行失败。{error}", file=sys.stderr)
        result = 1
    if result and len(sys.argv) == 1 and sys.stdin.isatty():
        input("按 Enter 退出。")
    raise SystemExit(result)
