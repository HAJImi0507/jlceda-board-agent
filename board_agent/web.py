"""Local interactive demo. Run python -m board_agent.web from the checkout."""
import argparse
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from .__main__ import diagnose, markdown
from .samples import MissingExampleError, bundle, load_example
from ._console import configure_console
from .agent import ReviewCancelled
from .eda_pair import SIZE_LIMIT, disconnect_client, pair
from . import eda_client
from .workspace import Workspace
from . import asbuilt, comparison, playback
from .casework import checklist_marks, mark_check, retained_csv
from .intake import review
from .launcher import PORT, capabilities
from .providers import ProviderError, available_modes, build, build_auto_candidates
from .session import SessionStore
from .report import session_markdown

ROOT = Path(__file__).resolve().parents[1]
ASSETS = Path(__file__).with_name("web_assets")
CASES = {"A": 2, "B": 3, "C": 2}
READ_TIMEOUT = 60
BODY_LIMIT = 68 * 1024 ** 2

_session_locks: dict[str, tuple] = {}
_locks_guard = threading.Lock()
_active_cancels: dict[str, threading.Event] = {}
LOCK_IDLE_SECONDS = 900

def register_cancel(keys: list[str]) -> threading.Event:
    event = threading.Event()
    with _locks_guard:
        for k in keys:
            if k:
                _active_cancels[k] = event
    return event


def unregister_cancel(keys: list[str], event: threading.Event):
    with _locks_guard:
        for k in keys:
            if k and _active_cancels.get(k) is event:
                del _active_cancels[k]


def trigger_cancel(session_id: str = "", request_id: str = "") -> bool:
    triggered = False
    with _locks_guard:
        for k in (request_id and f"req:{request_id}", session_id and f"sid:{session_id}"):
            if k and k in _active_cancels:
                _active_cancels[k].set()
                triggered = True
    return triggered


def _load_example(case_id):
    return load_example(case_id, ROOT)


def sample_bundle(case_id, stage=1):
    return bundle(case_id, stage, ROOT)


def session_lock(session_id):
    """One lock per session; never evict a lock that is currently held."""
    key = session_id or "anonymous"
    now = time.monotonic()
    with _locks_guard:
        for name, (lock, used) in list(_session_locks.items()):
            if name != key and not lock.locked() and now - used > LOCK_IDLE_SECONDS:
                del _session_locks[name]
        entry = _session_locks.get(key)
        if entry is None:
            entry = (threading.Lock(), now)
        _session_locks[key] = (entry[0], now)
        return entry[0]


def release_session_lock(session_id, lock):
    """Release ``lock`` and refresh its idle timestamp atomically."""
    key = session_id or "anonymous"
    with _locks_guard:
        if key in _session_locks and _session_locks[key][0] is lock:
            _session_locks[key] = (lock, time.monotonic())
        lock.release()


def ensure_session_id(data):
    """Give every request its own session before any lock is taken."""
    if data.get("session_id"):
        return data["session_id"]
    session = SessionStore().create({"source": "web", "mode": data.get("mode")})
    data["session_id"] = session.id
    return session.id


def case_preview(case_id):
    import csv
    folder, case, _ = _load_example(case_id)
    series = []
    for name, spec in case["captures"].items():
        with (folder / spec["file"]).open(encoding="utf-8-sig", newline="") as source:
            points = [[float(r[spec["time"]]), float(r[spec["channel"]])]
                      for r in csv.DictReader(source)]
        series.append({"label": name.upper(), "unit": spec["unit"],
                       "time_unit": spec["time_unit"], "file": spec["file"],
                       "point": spec["point"], "points": points})
    return {"board": case["board"], "project": Path(case["project"]).stem,
            "symptom": case["symptom"], "source": case["source"], "series": series}


def run_case(data):
    case_id = data["case"]
    stage = data["stage"]
    if case_id not in CASES or type(stage) is not int or not 0 <= stage < CASES[case_id]:
        raise ValueError("未知案例或轮次")
    folder, _, _ = _load_example(case_id)
    additions = []
    with TemporaryDirectory() as temp:
        if stage and case_id != "B":
            additions.append(folder / "followup.json")
        if stage and case_id == "B":
            def append_notes(filename, notes):
                path = Path(temp) / filename
                path.write_text(json.dumps({"case": "B", "source": "synthetic",
                                            "notes": notes}), encoding="utf-8")
                additions.append(path)

            baud = data["receiver"]
            if type(baud) is not int or not 1 <= baud <= 4000000:
                raise ValueError("接收波特率必须是 1 至 4000000 的整数")
            append_notes("接收配置.json", {"receiver_baud": baud})
            if stage == 2:
                rate = data["retest_rate"]
                rx = data["rx"].strip()
                if type(rate) is not int or not 1 <= rate <= 4000000:
                    raise ValueError("请填写有效的复测波特率")
                if not re.fullmatch(r"[A-Fa-f0-9]{2}(?: [A-Fa-f0-9]{2}){0,31}", rx):
                    raise ValueError("接收记录请填写 1 至 32 个十六进制字节，用空格分隔")
                append_notes("复测记录.json", {"retest": {"receiver_baud": rate,
                             "rx_hex": rx.upper(), "format": "8N1",
                             "only_receiver_changed": True}})
        mode = data.get("mode") or "auto"
        offline = mode == "offline"
        provider_modes = []
        if not offline:
            if mode == "auto":
                found, _ = build_auto_candidates(data.get("provider_config"))
                provider_modes = [p.name for p in found]
                if not provider_modes:
                    offline = True
            else:
                try:
                    build(mode, data.get("provider_config"))
                    provider_modes = [mode]
                except ProviderError:
                    offline = True
        report = None
        last_exc = None
        if not offline:
            for p_mode in provider_modes:
                try:
                    report = diagnose(folder / "case.json", additions, False, p_mode,
                                      provider_config=data.get("provider_config"))
                    break
                except (ValueError, ProviderError, subprocess.TimeoutExpired) as exc:
                    last_exc = exc
        if report is None:
            report = diagnose(folder / "case.json", additions, True, "dsh")
            if last_exc is not None:
                report["issues"] = list(report["issues"]) + [
                    f"模型后端运行失败，已降级为确定性模式：{last_exc}"]
    return {"engine": report["engine"], "findings": report["findings"],
            "next": report["next"], "reason": report["reason"],
            "issues": report["issues"], "markdown": markdown(report),
            "capture_sha256": report.get("capture_sha256"),
            "retest_binding": report.get("retest_binding")}


def resolve_locate(data, store=None):
    """Complete a locate command from the session's design index.

    The browser does not know whether a designator lives on a schematic page or
    on the PCB; guessing wrong would make the extension call the wrong select
    control, so the backend fills ``documentUuid`` and ``documentType`` in.
    """
    session_id = data.get("session_id")
    out = dict(data)
    if not session_id:
        if out.get("documentType") is None:
            out["documentType"] = 1
        return out
    session = (store or SessionStore()).load(session_id)
    index = session.state.get("design_index") or {}
    docs = index.get("documents") or []
    if not docs:
        raise ValueError("当前诊断没有可定位的图页，请先同步并分析工程。")
    if data.get("round") is not None and data["round"] != len(session.rounds):
        raise ValueError("定位结果属于历史轮次，请查看最新诊断。")
    ref, net = out.get("ref") or "", out.get("net") or ""
    uid = out.get("documentUuid") or ""
    candidates = [d for d in docs if d.get("uuid") and (not uid or d["uuid"] == uid)]
    for key, target in (("refs", ref), ("nets", net)):
        if not target or key not in index:
            continue
        matches = set(index[key].get(target, []))
        if not matches:
            raise ValueError(f"当前工程找不到 {target}，请重新同步后再定位。")
        candidates = [d for d in candidates if d["uuid"] in matches]
    object_ids = out.get("objectIds") or []
    if not isinstance(object_ids, list) or any(not isinstance(oid, str) for oid in object_ids):
        raise ValueError("无效的图元编号")
    for oid in object_ids:
        owners = (index.get("object_docs") or {}).get(oid)
        owners = owners if isinstance(owners, list) else [owners]
        candidates = [d for d in candidates if d["uuid"] in owners]
    if not candidates or not (ref or net or object_ids):
        raise ValueError("位号、网络或图元与目标图页不匹配，未执行定位。")
    identities = {(d.get("project"), d.get("board")) for d in candidates}
    if len(identities) != 1:
        raise ValueError("定位目标跨多个板号，请先选择目标板重新分析。")
    domain = out.get("targetDomain")
    if domain:
        if domain not in ("SCH", "PCB") or not ref:
            raise ValueError("请指定已解析的位号与原理图或 PCB。")
        domains = {"SCH", "SCH_PAGE"} if domain == "SCH" else {"PCB"}
        candidates = [d for d in candidates if d["domain"] in domains]
        if not candidates:
            raise ValueError("该位号未在指定类型的图页中找到，请核对最新工程。")
    candidates = [d for d in candidates if d["domain"] == "PCB"] or candidates
    if len(candidates) != 1:
        raise ValueError("定位目标不唯一，请指定图页。")
    entry = candidates[0]
    out.update(documentUuid=entry["uuid"], documentType=3 if entry["domain"] == "PCB" else 1,
               projectUuid=entry.get("project"), boardName=entry.get("board"))
    if ref:
        expected = entry.get("objects", {}).get(ref, [])
        if object_ids and expected and not set(object_ids).issubset(expected):
            raise ValueError("位号与所选图元不匹配，请重新分析工程。")
        if not object_ids:
            out["objectIds"] = expected
    return out


class Handler(BaseHTTPRequestHandler):
    timeout = READ_TIMEOUT
    protocol_version = "HTTP/1.1"

    def reply(self, status, body, mime="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
                         "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        route = urllib.parse.urlsplit(self.path).path
        assets = {"/": ("intake.html", "text/html"),
                  "/examples": ("index.html", "text/html"),
                  "/inspection.js": ("inspection.js", "text/javascript"),
                  "/inspection.css": ("inspection.css", "text/css"),
                  "/blind.js": ("blind.js", "text/javascript"),
                  "/intake.js": ("intake.js", "text/javascript"),
                  "/workspace.js": ("workspace.js", "text/javascript"),
                  "/field.js": ("field.js", "text/javascript"),
                  "/comparison.js": ("comparison.js", "text/javascript"),
                  "/comparison.css": ("comparison.css", "text/css"),
                  "/repairs.js": ("repairs.js", "text/javascript"),
                  "/guidance.js": ("guidance.js", "text/javascript"),
                  "/intake.css": ("intake.css", "text/css"),
                  "/app.js": ("app.js", "text/javascript"),
                  "/style.css": ("style.css", "text/css")}
        if route == "/board-agent.eext":
            for folder in (ROOT / "eda_extension", Path(__file__).with_name("bundled")):
                extension = folder / "board-agent.eext"
                if extension.is_file():
                    return self.reply(200, extension.read_bytes(), "application/octet-stream")
            return self.reply(404, {"error": "当前安装环境未包含嘉立创 EDA 插件 board-agent.eext。"})
        if route in assets:
            file, mime = assets[route]
            return self.reply(200, (ASSETS / file).read_bytes(), mime + "; charset=utf-8")
        if route in {"/api/case/" + c for c in CASES}:
            try:
                return self.reply(200, case_preview(route[-1]))
            except MissingExampleError as exc:
                return self.reply(404, {"error": str(exc)})
        if route == "/api/health":
            return self.reply(200, capabilities())
        if route == "/api/config":
            return self.reply(200, {"modes": ["offline", "openai_compat", "gemini", "dsh", "claude_cli"],
                                    "available": available_modes(), "capabilities": capabilities()})
        if route in ("/api/sessions", "/api/workspace"):
            host = self.headers.get("Host")
            port = self.server.server_port
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return self.reply(403, {"error": "请从本机诊断页面访问"})
            if route == "/api/workspace":
                try:
                    return self.reply(200, Workspace(SessionStore()).view())
                except (ValueError, OSError):
                    return self.reply(500, {"error": "无法加载项目列表。可从历史记录继续诊断。"})
            return self.reply(200, {"sessions": SessionStore().list_sessions(limit=20)})
        sample = re.fullmatch(r"/api/sample/([A-Z][0-9]?)(?:/([1-9]))?", route)
        if sample:
            host = self.headers.get("Host")
            port = self.server.server_port
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return self.reply(403, {"error": "请从本机诊断页面访问"})
            try:
                return self.reply(200, sample_bundle(sample[1], int(sample[2] or 1)))
            except ValueError as exc:
                return self.reply(404, {"error": str(exc)})
        if route.startswith("/api/session/"):
            host = self.headers.get("Host")
            port = self.server.server_port
            if host not in (f"127.0.0.1:{port}", f"localhost:{port}"):
                return self.reply(403, {"error": "请从本机诊断页面访问"})
            try:
                identifier = route[len("/api/session/"):]
                if identifier.endswith("/report.md"):
                    session = SessionStore().load(identifier[:-len("/report.md")])
                    body = session_markdown(session.state)
                    return self.reply(200, body.encode("utf-8"), "text/markdown; charset=utf-8")
                session = SessionStore().load(identifier)
            except ValueError as exc:
                return self.reply(404, {"error": str(exc)})
            try:
                marks = checklist_marks(session)
            except ValueError as exc:
                return self.reply(200, {**session.state, "checklist_warning": str(exc)})
            return self.reply(200, {**session.state, "checklist_marks": marks})
        return self.reply(404, {"error": "页面不存在"})

    def end_headers(self):
        if self.path.startswith("/api/eda/"):
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")
        super().end_headers()

    def do_OPTIONS(self):
        self.reply(204 if self.path.startswith("/api/eda/") else 403, b"")

    def read_json(self, limit):
        # The desktop editor streams its document with HTTP chunked transfer encoding.
        if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
            if not self.path.startswith("/api/eda/") or \
                    self.headers.get("Content-Length") is not None:
                raise ValueError("传输格式无效")
            body = bytearray()
            while True:
                line = self.rfile.readline(128)
                if not re.fullmatch(rb"[0-9a-fA-F]{1,12}\r\n", line):
                    raise ValueError("无效的数据分块")
                size = int(line.strip(), 16)
                if size > limit - len(body):
                    raise ValueError("图页超过大小限制")
                if size:
                    chunk = self.rfile.read(size)
                    if len(chunk) != size:
                        raise ValueError("图页传输中断")
                    body.extend(chunk)
                if self.rfile.read(2) != b"\r\n":
                    raise ValueError("图页传输不完整")
                if not size:
                    break
            return json.loads(body)
        size = int(self.headers.get("Content-Length", "0"))
        if not 0 < size <= limit:
            raise ValueError("请求长度无效")
        return json.loads(self.rfile.read(size))

    def stream_review(self, data):
        events: queue.Queue = queue.Queue()
        done = threading.Event()
        req_id = str(data.get("request_id") or "").strip()[:80]
        sid_hint = str(data.get("session_id") or "").strip()
        cancel_keys = [k for k in (req_id and f"req:{req_id}", sid_hint and f"sid:{sid_hint}") if k]
        cancel_event = register_cancel(cancel_keys)

        def worker():
            registered = list(cancel_keys)
            try:
                sid = ensure_session_id(data)
                sid_key = f"sid:{sid}"
                if sid_key not in registered:
                    with _locks_guard:
                        _active_cancels[sid_key] = cancel_event
                    registered.append(sid_key)
                lock = session_lock(sid)
                if not lock.acquire(blocking=False):
                    events.put(("error", {"error": "该会话的另一轮分析正在运行，请稍后重试"}))
                    return
                try:
                    result = review(data, on_step=lambda step: events.put(("step", step)),
                                    cancel_event=cancel_event)
                    events.put(("result", result))
                finally:
                    release_session_lock(sid, lock)
            except ReviewCancelled:
                events.put(("cancelled", {"message": "已停止本轮分析"}))
            except (ValueError, KeyError, TypeError, AttributeError,
                    zipfile.BadZipFile) as exc:
                events.put(("error", {"error": str(exc)}))
            except Exception as exc:  # noqa: BLE001 - reported to the browser
                events.put(("error", {"error": "诊断暂时无法完成：" + str(exc)}))
            finally:
                unregister_cancel(registered, cancel_event)
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while not done.is_set() or not events.empty():
                try:
                    name, payload = events.get(timeout=1)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                body = json.dumps(payload, ensure_ascii=False)
                self.wfile.write(f"event: {name}\ndata: {body}\n\n".encode())
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            # Signal cooperative cancellation; the worker thread itself releases session_lock.
            cancel_event.set()
        self.close_connection = True

    def do_POST(self):
        routes = {"/api/run", "/api/playback", "/api/review/preview", "/api/review", "/api/review/cancel", "/api/config/test", "/api/workspace",
                  "/api/field/capture", "/api/field/check", "/api/field/boards", "/api/field/wave",
                  "/api/client/projects", "/api/client/sync", "/api/client/locate",
                  "/api/client/disconnect"}
        if self.path not in routes and not self.path.startswith("/api/eda/"):
            return self.reply(404, {"error": "接口不存在"})
        host = self.headers.get("Host")
        port = self.server.server_port
        if host not in (f"127.0.0.1:{port}", f"localhost:{port}") or (
                not self.path.startswith("/api/eda/")
                and self.headers.get("Origin") != "http://" + host):
            return self.reply(403, {"error": "请从本机诊断页面运行"})
        if self.headers.get_content_type() != "application/json":
            return self.reply(415, {"error": "需要 JSON 格式"})
        try:
            limit = {"/api/review": BODY_LIMIT, "/api/review/preview": BODY_LIMIT,
                     "/api/field/wave": BODY_LIMIT, "/api/config/test": 4096,
                     "/api/review/cancel": 4096}.get(
                self.path, SIZE_LIMIT if self.path == "/api/eda/send" else 8192)
            data = self.read_json(limit)
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            return self.reply(400, {"error": str(exc)})
        if data.get("mode") == "scripted":
            return self.reply(400, {"error": "不允许通过 HTTP 指定 scripted 模式"})
        if self.path == "/api/review/cancel":
            cancelling = trigger_cancel(
                str(data.get("session_id") or "").strip(),
                str(data.get("request_id") or "").strip(),
            )
            return self.reply(200, {"ok": True, "cancelling": cancelling})
        if self.path == "/api/review" and data.get("stream"):
            return self.stream_review(data)
        try:
            if self.path == "/api/field/capture":
                return self.reply(200, retained_csv(SessionStore(), data), "application/octet-stream")
            if self.path == "/api/field/check":
                result = mark_check(SessionStore(), data)
            elif self.path == "/api/field/wave":
                result = comparison.request(SessionStore(), data)
            elif self.path == "/api/field/boards":
                result = asbuilt.change(SessionStore(), data)
            elif self.path == "/api/workspace":
                result = Workspace(SessionStore()).change(data)
            elif self.path == "/api/client/projects":
                result = eda_client.projects()
            elif self.path == "/api/client/disconnect":
                result = disconnect_client(data.get("code"))
            elif self.path == "/api/client/sync":
                result = eda_client.sync(data.get("window"), port)
            elif self.path == "/api/client/locate":
                if not data.get("session_id") or type(data.get("round")) is not int:
                    raise ValueError("请先完成诊断，再从最新报告定位。")
                result = eda_client.locate(resolve_locate(data), port)
            elif self.path.startswith("/api/eda/"):
                action = self.path.rsplit("/", 1)[1]
                if action == "locate":
                    data = resolve_locate(data)
                result = pair(action, data)
            elif self.path == "/api/playback":
                result = playback.request(data)
            elif self.path == "/api/review/preview":
                result = review(data, _preview=True)
            elif self.path == "/api/review":
                sid = ensure_session_id(data)
                lock = session_lock(sid)
                if not lock.acquire(blocking=False):
                    return self.reply(409, {"error": "该会话的另一轮分析正在运行，请稍后重试"})
                try:
                    result = review(data)
                finally:
                    release_session_lock(sid, lock)
            elif self.path == "/api/config/test":
                result = self.test_provider(data)
            else:
                result = run_case(data)
        except MissingExampleError as exc:
            return self.reply(404, {"error": str(exc)})
        except (ValueError, KeyError, TypeError, AttributeError, zipfile.BadZipFile) as exc:
            return self.reply(400, {"error": str(exc)})
        except (OSError, RuntimeError, subprocess.TimeoutExpired, ProviderError) as exc:
            return self.reply(503, {"error": "诊断暂时无法完成：" + str(exc)})
        self.reply(200, result)

    @staticmethod
    def test_provider(data):
        mode = data.get("mode")
        if mode == "offline":
            return {"ok": True, "mode": "offline", "detail": "确定性模式无需连接"}
        if mode == "scripted":
            return {"ok": False, "mode": mode, "detail": "不支持通过接口测试 scripted 模式"}
        cfg = data.get("config") or {}
        if mode in ("auto", None):
            candidates, reasons = build_auto_candidates(cfg)
            if not candidates:
                return {"ok": False, "mode": "auto", "detail": "没有可用的模型后端（" + "；".join(reasons) + "）"}
            errors = list(reasons)
            for candidate in candidates:
                try:
                    turn = candidate.complete("只回复 OK。", [{"role": "user", "text": "连通性测试"}], [])
                    return {"ok": True, "mode": "auto", "provider": turn.get("provider"),
                            "model": turn.get("model"), "detail": (turn.get("text") or "")[:120]}
                except ProviderError as exc:
                    errors.append(f"{candidate.name}: {exc}")
            return {"ok": False, "mode": "auto", "detail": "；".join(errors)[:400]}
        try:
            provider = build(mode, cfg)
        except ProviderError as exc:
            return {"ok": False, "mode": mode, "detail": str(exc)}
        try:
            turn = provider.complete("只回复 OK。", [{"role": "user", "text": "连通性测试"}], [])
        except ProviderError as exc:
            return {"ok": False, "mode": mode, "detail": str(exc)}
        if mode == "claude_cli" and not re.fullmatch(r"OK[.!。！]?", (turn.get("text") or "").strip(), re.I):
            return {"ok": False, "mode": mode, "detail": "模型未按要求回复 OK，请检查本机 CLI 的配置。"}
        return {"ok": True, "mode": mode, "provider": turn.get("provider"),
                "model": turn.get("model"), "detail": (turn.get("text") or "")[:120]}


ALLOWED_ENV_KEYS = {
    "BOARD_AGENT_API_BASE",
    "BOARD_AGENT_API_KEY",
    "BOARD_AGENT_MODEL",
    "GEMINI_API_KEY",
    "BOARD_AGENT_GEMINI_MODEL",
    "BOARD_AGENT_DSH",
}


def load_dotenv(path: Path) -> int:
    """Load allowlisted API settings from a local .env file without overriding os.environ."""
    if not path.is_file():
        return 0
    loaded = 0
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if key not in ALLOWED_ENV_KEYS:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if value and key not in os.environ:
            os.environ[key] = value
            loaded += 1
    return loaded


def main(argv=None) -> int:
    configure_console()
    parser = argparse.ArgumentParser(description="Board Agent 本机 Web 联合诊断工作台")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=PORT, help=f"监听端口（默认 {PORT}）")
    parser.add_argument("--env-file", type=Path, metavar="PATH",
                        help="指定环境配置文件，默认仅在源码仓库加载根目录的 .env")
    parser.add_argument("--open", action="store_true", help="启动后自动用默认浏览器打开工作台")
    args = parser.parse_args(argv)
    if args.env_file is not None:
        load_dotenv(args.env_file)
    elif (ROOT / "pyproject.toml").is_file():
        load_dotenv(ROOT / ".env")
    if not 0 <= args.port <= 65535:
        parser.error("端口应为 0 到 65535，0 表示自动选择空闲端口")
    if args.host not in ("127.0.0.1", "localhost"):
        print("提示：本机 API 校验仅放行回环访问，请使用 127.0.0.1 或 localhost。", file=sys.stderr)
    try:
        listener = ThreadingHTTPServer((args.host, args.port), Handler)
    except OSError as exc:
        print(f"无法监听 {args.host}:{args.port}。请确认端口空闲，或用 --port 0 自动选择。{exc}", file=sys.stderr)
        return 1
    with listener as server:
        port = args.port or server.server_port
        if port != PORT:
            print(f"提示：嘉立创 EDA 插件默认连接 127.0.0.1:{PORT}，当前监听端口为 {port}。",
                  file=sys.stderr)
        url = f"http://{args.host}:{port}/"
        print(f"Board Agent: {url}", flush=True)
        if args.open:
            threading.Timer(0.6, webbrowser.open, args=(url,)).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
