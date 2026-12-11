"""Local interactive demo. Run python -m board_agent.web from the checkout."""
import json
import queue
import re
import subprocess
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory

from .__main__ import diagnose, load, markdown
from .eda_pair import SIZE_LIMIT, pair
from .intake import review
from .providers import ProviderError, available_modes, build, build_auto_candidates
from .session import SessionStore

ROOT = Path(__file__).resolve().parents[1]
ASSETS = Path(__file__).with_name("web_assets")
CASES = {"A": 2, "B": 3, "C": 2}
PORT = 8765
READ_TIMEOUT = 60
BODY_LIMIT = 68 * 1024 ** 2

_session_locks: dict[str, tuple] = {}
_locks_guard = threading.Lock()
LOCK_IDLE_SECONDS = 900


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
    folder = ROOT / "examples" / case_id
    case = load(folder / "case.json")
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
    folder = ROOT / "examples" / case_id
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
                    report = diagnose(folder / "case.json", additions, False, p_mode)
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
    index = {}
    session_id = data.get("session_id")
    if session_id:
        try:
            index = (store or SessionStore()).load(session_id).state.get("design_index") or {}
        except ValueError:
            index = {}
    documents = {d["uuid"]: d for d in index.get("documents", [])}
    ref = data.get("ref") or ""
    net = data.get("net") or ""
    object_ids = list(data.get("objectIds") or [])
    document_uuid = data.get("documentUuid") or ""
    if not document_uuid and object_ids:
        for oid in object_ids:
            found = (index.get("object_docs") or {}).get(oid)
            if found:
                document_uuid = found
                break
    if not document_uuid and ref:
        candidates = index.get("refs", {}).get(ref, [])
        # Prefer PCB when a ref exists on both schematic and PCB.
        pcb_first = [u for u in candidates if (documents.get(u) or {}).get("domain") == "PCB"]
        document_uuid = (pcb_first or candidates)[0] if candidates else ""
    if not document_uuid and net:
        candidates = (index.get("nets") or {}).get(net, [])
        pcb_first = [u for u in candidates if (documents.get(u) or {}).get("domain") == "PCB"]
        document_uuid = (pcb_first or candidates)[0] if candidates else ""
    entry = documents.get(document_uuid)
    if entry:
        data["documentUuid"] = document_uuid
        data["documentType"] = 3 if entry.get("domain") == "PCB" else 1
    elif data.get("documentType") is None:
        data["documentType"] = 1
    if not data.get("objectIds") and ref and entry:
        data["objectIds"] = entry.get("objects", {}).get(ref, [])
    return data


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
        assets = {"/": ("intake.html", "text/html"),
                  "/examples": ("index.html", "text/html"),
                  "/intake.js": ("intake.js", "text/javascript"),
                  "/intake.css": ("intake.css", "text/css"),
                  "/app.js": ("app.js", "text/javascript"),
                  "/style.css": ("style.css", "text/css")}
        if self.path == "/board-agent.eext":
            return self.reply(200, (ROOT / "eda_extension" / "board-agent.eext").read_bytes(),
                              "application/octet-stream")
        if self.path in assets:
            file, mime = assets[self.path]
            return self.reply(200, (ASSETS / file).read_bytes(), mime + "; charset=utf-8")
        if self.path in {"/api/case/" + c for c in CASES}:
            return self.reply(200, case_preview(self.path[-1]))
        if self.path == "/api/config":
            return self.reply(200, {"modes": ["offline", "openai_compat", "gemini", "dsh"],
                                    "available": available_modes()})
        if self.path.startswith("/api/session/"):
            try:
                session = SessionStore().load(self.path.rsplit("/", 1)[1])
            except ValueError as exc:
                return self.reply(404, {"error": str(exc)})
            return self.reply(200, session.state)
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

        def worker():
            try:
                sid = ensure_session_id(data)
                lock = session_lock(sid)
                if not lock.acquire(blocking=False):
                    events.put(("error", {"error": "该会话的另一轮分析正在运行，请稍后重试"}))
                    return
                try:
                    result = review(data, on_step=lambda step: events.put(("step", step)))
                    events.put(("result", result))
                finally:
                    release_session_lock(sid, lock)
            except (ValueError, KeyError, TypeError, AttributeError,
                    zipfile.BadZipFile) as exc:
                events.put(("error", {"error": str(exc)}))
            except Exception as exc:  # noqa: BLE001 - reported to the browser
                events.put(("error", {"error": "诊断暂时无法完成：" + str(exc)}))
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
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
        self.close_connection = True

    def do_POST(self):
        routes = {"/api/run", "/api/review", "/api/config/test"}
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
            limit = {"/api/review": BODY_LIMIT, "/api/config/test": 4096}.get(
                self.path, SIZE_LIMIT if self.path == "/api/eda/send" else 8192)
            data = self.read_json(limit)
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
            return self.reply(400, {"error": str(exc)})
        if self.path == "/api/review" and data.get("stream"):
            return self.stream_review(data)
        try:
            if self.path.startswith("/api/eda/"):
                action = self.path.rsplit("/", 1)[1]
                if action == "locate":
                    data = resolve_locate(data)
                result = pair(action, data)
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
        try:
            provider = build(mode, data.get("config") or {})
        except ProviderError as exc:
            return {"ok": False, "mode": mode, "detail": str(exc)}
        try:
            turn = provider.complete("只回复 OK。", [{"role": "user", "text": "连通性测试"}], [])
        except ProviderError as exc:
            return {"ok": False, "mode": mode, "detail": str(exc)}
        return {"ok": True, "mode": mode, "provider": turn.get("provider"),
                "model": turn.get("model"), "detail": (turn.get("text") or "")[:120]}


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", PORT), Handler) as server:
        print(f"Board Agent: http://127.0.0.1:{PORT}/", flush=True)
        server.serve_forever()
