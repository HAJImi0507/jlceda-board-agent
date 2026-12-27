"""Read-only integration with a user-selected, already open EasyEDA desktop window.

Only the bundled bridge runs in the editor. Neither JavaScript, command paths,
project paths nor arbitrary process arguments are accepted from HTTP clients.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import zipfile

from .eda_pair import bind_client, client_for, drop_client, pair


_busy = threading.Lock()
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
_BUNDLE = Path(__file__).with_name("bundled") / "board-agent.eext"


def executable():
    """Use the installed desktop client, never an uploaded file."""
    for name in ("lceda-pro", "easyeda-pro"):
        found = shutil.which(name + (".exe" if os.name == "nt" else ""))
        if found and Path(found).is_absolute():
            return Path(found)
        base = os.environ.get("LOCALAPPDATA")
        if base:
            candidate = Path(base) / "Programs" / name / (name + ".exe")
            if candidate.is_file():
                return candidate
    return None


def _run(args, *, script=None, timeout=12):
    client = executable()
    if not client:
        raise ValueError("未发现支持命令行的嘉立创 EDA 专业版客户端。可使用扩展配对或导入工程文件。")
    try:
        result = subprocess.run(
            [str(client), *args], input=script, capture_output=True, encoding="utf-8", errors="replace",
            timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("EDA 操作超时。请等待客户端加载完毕，再重新同步。") from exc
    except OSError as exc:
        raise ValueError("无法运行嘉立创 EDA 命令行，请检查客户端安装。") from exc
    try:
        data = json.loads(result.stdout.lstrip("\ufeff"))
    except (ValueError, RecursionError) as exc:
        raise ValueError("未收到客户端的有效响应，请检查版本或改用扩展配对。") from exc
    if result.returncode or not isinstance(data, dict) or data.get("ok") is not True:
        error = data.get("error") if isinstance(data, dict) else None
        detail = str(error.get("message", "") if isinstance(error, dict) else "")
        # Avoid displaying CLI diagnostics which can contain filesystem paths or scripts.
        for keyword, hint in (
            ("多块板", "当前工程有多块板，请先在 EDA 激活目标板上的图页。"),
            ("图页已切换", "当前图页发生变化，请重新同步。"),
            ("工程尚未就绪", "请在 EDA 中打开工程，等待加载完成后重试。"),
            ("没有可同步", "当前工程没有可同步的原理图或 PCB。"),
            ("已绑定另一", "检测到不同工程或板号，请选择单块板后重试。"),
            ("权限", "请检查客户端外部交互权限，或改用文件导入。"),
            ("超时", "目标图页尚未就绪，请等待后重试。"),
        ):
            if keyword in detail:
                raise ValueError(hint)
        raise ValueError("EDA 客户端未完成操作，请检查窗口状态和本机连接，或改用扩展配对。")
    return data.get("value")


def projects():
    """Return window handles and human-readable labels only, never a project path."""
    sessions = _run(["session", "list"])
    if not isinstance(sessions, list):
        raise ValueError("客户端无法列出窗口，请改用扩展配对。")
    choices = []
    for session in sessions:
        if not isinstance(session, dict) or session.get("status") not in (None, "alive"):
            continue
        token = str(session.get("sessionId") or "")
        if not _SESSION.fullmatch(token):
            continue
        path = session.get("path")
        if not path and session.get("headless"):
            continue
        title = str(path or session.get("title") or "工程窗口").replace("\\", "/").rsplit("/", 1)[-1]
        choices.append({"id": token, "title": title[:130], "hidden": bool(session.get("headless"))})
    return {"projects": sorted(choices, key=lambda option: option["hidden"])}


def _invoke(session, action, code, port):
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ValueError("请选择已打开的 EDA 工程窗口。")
    if action not in ("sync", "locate") or not re.fullmatch(r"[a-f0-9]{24}", code):
        raise ValueError("直连请求无效，请重新同步。")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("本机端口无效。")
    if not any(item["id"] == session for item in projects()["projects"]):
        raise ValueError("选择的 EDA 窗口已经关闭，请刷新工程列表。")
    # Use stdin: a pairing secret must never appear in the process command line.
    options = json.dumps({"code": code, "port": port, "action": action})
    try:
        with zipfile.ZipFile(_BUNDLE) as package:
            bridge = package.read("dist/index.js").decode("utf-8")
    except (OSError, KeyError, zipfile.BadZipFile, UnicodeError) as exc:
        raise ValueError("直连组件缺失或损坏，请重新解压完整安装包。") from exc
    script = ('"use strict";\nconst boardAgentChannel = ' + options + ";\n" + bridge
              + "\nreturn await edaEsbuildExportName.runClient();")
    timeout = 120 if action == "sync" else 30
    response = _run(["invoke", "--session", session, "--code-file", "-", "--timeout",
                     str(timeout * 1000)], script=script, timeout=timeout + 5)
    if not isinstance(response, dict) or response.get("ok") is not True:
        raise ValueError("未收到 EDA 运行结果，暂未确认成功。")


def sync(session, port):
    """Stage one complete board. Never expose partial uploads as a successful batch."""
    if not _busy.acquire(blocking=False):
        raise ValueError("另一个 EDA 操作尚未结束，请稍后重试。")
    code = None
    try:
        token = pair("start", {})
        code = token["code"]
        _invoke(session, "sync", code, port)
        status = pair("status", {"code": code})
        if not status["batch_done"] or not status["documents"] or not (status["project"] or {}).get("projectUuid"):
            raise ValueError("未收到完整工程或工程标识，请在 EDA 中打开目标板后重试。")
        seconds = bind_client(code, session)
        result = {"code": code, "seconds": seconds, "count": status["documents"], "project": status["project"]}
        code = None
        return result
    finally:
        if code:
            drop_client(code)
        _busy.release()


def locate(resolved, port):
    """Only verified locations in the most recent round may reach the editor."""
    if not _busy.acquire(blocking=False):
        raise ValueError("另一个 EDA 操作尚未结束，请稍后重试。")
    try:
        code = resolved.get("code")
        session = client_for(code, resolved.get("projectUuid"), resolved.get("boardName"))
        command = pair("locate", resolved)
        try:
            _invoke(session, "locate", code, port)
            receipt = pair("locate-status", {"code": code, "id": command["id"]})
            if receipt["state"] not in ("selected", "failed"):
                raise ValueError("未收到 EDA 的选中回执。")
            return receipt
        except ValueError as exc:
            # A delayed poll must never select a stale object on the next click.
            drop_client(code)
            raise ValueError(f"{exc} 请重新直连同步后再定位。") from exc
    finally:
        _busy.release()
