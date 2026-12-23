"""Zero-dependency Model Context Protocol (MCP) server for Board Agent.

Exposes Board Agent's deterministic read-only hardware diagnosis tools (JLCEDA
project parser, net topology tracer, schematic/PCB consistency checker,
oscilloscope/logic-analyzer waveform & I2C analyzer, firmware pin-mux checker,
image ROI cropper, and the 68-fault PCB/PCBA knowledge base) over standard
MCP JSON-RPC 2.0 stdio transport.

Run directly with::

    python -X utf8 -m board_agent.mcp_server
    python -X utf8 -m board_agent.mcp_server --project path/to/board.epro
    python -X utf8 -m board_agent.mcp_server --root path/to/workspace
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import tempfile
from pathlib import Path

from .eda_parser import BoardIR, ParseError, parse_path
from .evidence import TIME_ALIASES, VALUE_ALIASES, normalize_time_unit, normalize_value_unit
from .intake import wave as summarize_wave
from .knowledge import load_catalog
from .tools import TOOL_NAMES, TOOL_SCHEMAS, EvidenceStore, ToolBox, ToolError

SERVER_NAME = "board-agent"
SERVER_VERSION = "2.1.0"
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")
MAX_FILE_BYTES = 48 * 1024 * 1024

DESIGN_EXTS = {".epro", ".epro2", ".eprj3", ".esch", ".esch2", ".epcb", ".epcb2", ".zip"}
FIRMWARE_EXTS = {".ioc", ".c", ".h", ".cpp", ".hpp", ".txt", ".dts", ".dtsi", ".conf", ".ini"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}


def _sha256_file(path: Path) -> str:
    if path.is_dir():
        digest = hashlib.sha256()
        for child in sorted(p for p in path.rglob("*") if p.is_file()):
            rel = child.relative_to(path).as_posix().encode("utf-8")
            digest.update(rel + b"\0" + hashlib.sha256(child.read_bytes()).digest())
        return digest.hexdigest()
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _detect_evidence_kind(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".csv":
        return "csv"
    if ext in FIRMWARE_EXTS:
        return "firmware"
    if ext in IMAGE_EXTS:
        return "image"
    raise ValueError(
        f"不支持的证据文件类型 {ext or '(无扩展名)'}；支持波形 .csv、固件 .ioc/.c/.h/.txt 或板照 .png/.jpg/.webp。"
    )


def _mcp_tool_definitions() -> list[dict]:
    """Build MCP tool list: 2 read-only loaders + 7 core ToolBox tools."""
    tools = [
        {
            "name": "load_eda_project",
            "description": (
                "加载嘉立创 EDA 专业版工程（.epro/.epro2/.eprj3/.esch2/.epcb2 或工程文件夹）到当前只读诊断会话，"
                "返回板卡总览、器件/网络数量与安全告警。绝不修改原工程文件。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "工程文件或工程目录路径",
                    },
                    "merge": {
                        "type": "boolean",
                        "description": "是否追加合并到已加载工程（默认 false 替换当前工程）",
                    },
                },
                "required": ["path"],
            },
            "annotations": READ_ONLY_ANNOTATIONS,
        },
        {
            "name": "load_evidence_file",
            "description": (
                "向当前只读诊断会话注册一份测量证据文件（示波器/逻辑分析仪波形 .csv、固件 .ioc/.c/.h/.txt、"
                "或板照 .png/.jpg/.webp），返回分配的 evidence_id（如 E1）与结构摘要。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "证据文件路径"},
                    "kind": {
                        "type": "string",
                        "enum": ["auto", "csv", "firmware", "image"],
                        "description": "证据类型，默认按扩展名自动判断",
                    },
                    "channel": {"type": "string", "description": "可选（CSV）：主通道列名"},
                    "secondary_channel": {
                        "type": "string",
                        "description": "可选（CSV I²C 双通道）：第二通道列名",
                    },
                    "time_unit": {
                        "type": "string",
                        "enum": ["s", "ms", "us", "ns"],
                        "description": "可选（CSV）：显式声明时间列单位",
                    },
                    "unit": {
                        "type": "string",
                        "enum": ["V", "mV", "uV", "logic"],
                        "description": "可选（CSV）：显式声明主通道数值单位",
                    },
                    "task": {
                        "type": "string",
                        "enum": ["auto", "dc", "ripple", "uart", "i2c"],
                        "description": "可选（CSV）：波形分析模式",
                    },
                    "point": {"type": "string", "description": "可选（CSV）：物理测点标签，如 R7-1 / SCL"},
                },
                "required": ["path"],
            },
            "annotations": READ_ONLY_ANNOTATIONS,
        },
    ]

    for schema in TOOL_SCHEMAS:
        params = json.loads(json.dumps(schema["parameters"]))
        # Allow one-shot file_path convenience for file-backed tools in MCP clients.
        if schema["name"] in ("analyze_waveform", "parse_firmware_config", "inspect_image_roi"):
            params["properties"]["file_path"] = {
                "type": "string",
                "description": "可选：直接传本地文件路径自动注册并分析（与 evidence_id 二选一）",
            }
            if schema["name"] == "analyze_waveform":
                params["properties"]["time_unit"] = {
                    "type": "string",
                    "enum": ["s", "ms", "us", "ns"],
                    "description": "可选（搭配 file_path）：显式声明时间单位",
                }
                params["properties"]["unit"] = {
                    "type": "string",
                    "enum": ["V", "mV", "uV", "logic"],
                    "description": "可选（搭配 file_path）：显式声明数值单位",
                }
            params["required"] = [r for r in params.get("required", []) if r != "evidence_id"]
        tools.append({
            "name": schema["name"],
            "description": schema["description"],
            "inputSchema": params,
            "annotations": READ_ONLY_ANNOTATIONS,
        })
    return tools


class BoardAgentMcpServer:
    """Stateful read-only MCP session wrapping :class:`board_agent.tools.ToolBox`."""

    def __init__(self, allowed_root: Path | None = None, workspace: Path | None = None):
        self.allowed_root = allowed_root.resolve() if allowed_root is not None else None
        self._temp_dir = None
        if workspace is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="board-agent-mcp-")
            self.workspace = Path(self._temp_dir.name)
        else:
            self.workspace = Path(workspace)
        self.ir: BoardIR | None = None
        self.store = EvidenceStore()
        self.toolbox = ToolBox(ir=None, store=self.store, workspace=self.workspace)
        self._next_id = 1
        self._loaded_projects: list[dict] = []
        self._initialized = False

    def close(self):
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def _resolve_path(self, raw_path: str) -> Path:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise ValueError("path 必须是非空路径字符串。")
        candidate = Path(raw_path.strip()).expanduser()
        if not candidate.is_absolute() and self.allowed_root is not None:
            candidate = self.allowed_root / candidate
        resolved = candidate.resolve()
        if self.allowed_root is not None:
            try:
                resolved.relative_to(self.allowed_root)
            except ValueError as exc:
                raise ValueError(
                    f"安全限制：拒绝访问允许根目录之外的路径（允许根目录：{self.allowed_root}）。"
                ) from exc
        if not resolved.exists():
            raise ValueError(f"路径不存在：{resolved}")
        return resolved

    def _rebuild_toolbox(self):
        verified = set(self.toolbox.verified_evidence)
        modes = dict(self.toolbox.verified_waveform_modes)
        self.toolbox = ToolBox(ir=self.ir, store=self.store, workspace=self.workspace)
        self.toolbox.verified_evidence = verified
        self.toolbox.verified_waveform_modes = modes

    def load_eda_project(self, path: str, merge: bool = False) -> dict:
        if not isinstance(merge, bool):
            raise ValueError("merge 必须是布尔值。")
        resolved = self._resolve_path(path)
        if resolved.is_file():
            if resolved.stat().st_size > MAX_FILE_BYTES:
                raise ValueError("工程文件超过 48 MiB 限制。")
            if resolved.suffix.lower() not in DESIGN_EXTS:
                raise ValueError(
                    f"不支持的工程文件扩展名 {resolved.suffix}；支持 {sorted(DESIGN_EXTS)}。"
                )
        parsed = parse_path(resolved)
        if merge and self.ir is not None:
            for doc in parsed.documents:
                self.ir.add(doc)
            self.ir.warnings.extend(parsed.warnings)
        else:
            self.ir = parsed
            self._loaded_projects = []
        self._rebuild_toolbox()
        digest = _sha256_file(resolved)
        record = {
            "path": str(resolved),
            "name": resolved.name,
            "sha256": digest,
            "boards": parsed.board_names(),
        }
        self._loaded_projects.append(record)
        return {
            "loaded": record,
            "overview": self.ir.overview(),
            "cross_board": self.ir.cross_board(),
            "warnings": list(self.ir.warnings),
        }

    def load_evidence_file(self, path: str, kind: str = "auto",
                           channel: str | None = None,
                           secondary_channel: str | None = None,
                           time_unit: str | None = None,
                           unit: str | None = None,
                           task: str = "auto",
                           point: str | None = None) -> dict:
        resolved = self._resolve_path(path)
        if not resolved.is_file():
            raise ValueError(f"证据路径必须是文件：{resolved}")
        if resolved.stat().st_size > MAX_FILE_BYTES:
            raise ValueError("证据文件超过 48 MiB 限制。")
        resolved_kind = _detect_evidence_kind(resolved) if kind == "auto" else kind
        if resolved_kind not in ("csv", "firmware", "image"):
            raise ValueError(f"不支持的证据类型：{resolved_kind}")
        raw = resolved.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        eid = f"E{self._next_id}"
        self._next_id += 1

        spec: dict = {}
        if resolved_kind == "csv":
            if channel:
                spec["channel"] = str(channel).strip()
            if secondary_channel:
                spec["secondary_channel"] = str(secondary_channel).strip()
            if time_unit:
                nt = normalize_time_unit(time_unit)
                if str(nt).lower() not in TIME_ALIASES:
                    raise ValueError(f"不支持的时间单位：{time_unit}")
                spec["time_unit"] = TIME_ALIASES[str(nt).lower()]
            if unit:
                nv = normalize_value_unit(unit)
                if str(nv).lower() not in VALUE_ALIASES:
                    raise ValueError(f"不支持的数值单位：{unit}")
                spec["unit"] = VALUE_ALIASES[str(nv).lower()]
            if task and task != "auto":
                if task not in ("dc", "ripple", "uart", "i2c"):
                    raise ValueError(f"不支持的波形分析模式：{task}")
                spec["task"] = task
            if point:
                spec["point"] = str(point).strip()

        item = {
            "id": eid,
            "name": resolved.name,
            "kind": resolved_kind,
            "path": str(resolved),
            "raw": raw,
            "sha256": digest,
            "spec": spec,
        }
        summary: dict = {"evidence_id": eid, "name": resolved.name,
                         "kind": resolved_kind, "sha256": digest}
        if resolved_kind == "csv":
            wave_info = summarize_wave(raw, spec)
            item["summary"] = (
                f"{resolved.name} · {wave_info['samples']} 点"
                + (f" · {wave_info['instrument_format']}" if wave_info.get("instrument_format") else "")
            )
            summary["wave_preview"] = wave_info
        else:
            item["summary"] = f"{resolved.name} ({len(raw)} bytes)"
        self.store.add(item)
        return summary

    def call_tool(self, name: str, arguments: dict | None) -> dict:
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            raise ValueError("tools/call 的 arguments 必须是 JSON 对象。")
        if name == "load_eda_project":
            return self.load_eda_project(**args)
        if name == "load_evidence_file":
            return self.load_evidence_file(**args)
        if name not in TOOL_NAMES:
            raise ValueError(f"未知工具：{name}")
        call_args = dict(args)
        file_path = call_args.pop("file_path", None)
        t_unit = call_args.pop("time_unit", None)
        v_unit = call_args.pop("unit", None)
        if file_path and not call_args.get("evidence_id"):
            expected_kind = {
                "analyze_waveform": "csv",
                "parse_firmware_config": "firmware",
                "inspect_image_roi": "image",
            }.get(name, "auto")
            loaded = self.load_evidence_file(
                file_path,
                kind=expected_kind,
                channel=call_args.get("channel"),
                secondary_channel=call_args.get("secondary_channel"),
                time_unit=t_unit,
                unit=v_unit,
                task=call_args.get("task") or "auto",
            )
            call_args["evidence_id"] = loaded["evidence_id"]
        elif name == "analyze_waveform" and (t_unit or v_unit):
            eid = call_args.get("evidence_id")
            if eid:
                item = self.store.get(eid)
                spec = dict(item.get("spec") or {})
                if t_unit:
                    spec["time_unit"] = normalize_time_unit(t_unit)
                if v_unit:
                    spec["unit"] = normalize_value_unit(v_unit)
                item["spec"] = spec
        return self.toolbox.call(name, call_args)

    def read_resource(self, uri: str) -> dict:
        if uri == "board-agent://knowledge/catalog":
            catalog = load_catalog()
            faults = catalog.get("faults", [])
            domains: dict[str, int] = {}
            for f in faults:
                domains[f["domain"]] = domains.get(f["domain"], 0) + 1
            payload = {
                "version": catalog.get("version"),
                "total_faults": len(faults),
                "domains": domains,
                "items": [
                    {
                        "id": f["id"],
                        "name": f.get("name") or f["id"],
                        "domain": f["domain"],
                        "tier": f["tier"],
                        "requires_lab_fa": bool(f.get("lab_escalation")),
                    }
                    for f in faults
                ],
            }
            return {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        if uri == "board-agent://session/overview":
            payload = {
                "projects": list(self._loaded_projects),
                "board_overview": self.ir.overview() if self.ir is not None else None,
                "evidence_cards": self.store.cards(),
                "verified_evidence": sorted(self.toolbox.verified_evidence),
                "allowed_root": str(self.allowed_root) if self.allowed_root else None,
            }
            return {
                "uri": uri,
                "mimeType": "application/json",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        raise ValueError(f"未知资源 URI：{uri}")

    def handle_message(self, message: dict) -> dict | None:
        """Process one decoded JSON-RPC 2.0 request/notification.

        Returns a JSON-RPC response dict, or ``None`` for notifications.
        """
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
            }
        method = message.get("method")
        req_id = message.get("id")
        is_notification = "id" not in message

        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Missing method"},
            }

        # Notifications do not produce responses.
        if method.startswith("notifications/"):
            if method == "notifications/initialized":
                self._initialized = True
            return None

        params = message.get("params") or {}
        if not isinstance(params, dict):
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "params must be a JSON object"},
            }

        try:
            if method == "initialize":
                req_ver = params.get("protocolVersion")
                version = req_ver if req_ver in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[-1]
                result = {
                    "protocolVersion": version,
                    "capabilities": {
                        "tools": {"listChanged": False},
                        "resources": {"listChanged": False},
                    },
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    "instructions": (
                        "Board Agent 只读硬件诊断 MCP Server：先用 load_eda_project / load_evidence_file "
                        "加载嘉立创 EDA 工程、波形 CSV、固件或板照，再调用只读工具做确定性核查与 68 类故障知识库检索。"
                    ),
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": _mcp_tool_definitions()}
            elif method == "tools/call":
                tool_name = params.get("name")
                if not isinstance(tool_name, str) or not tool_name:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Missing tool name"},
                    }
                try:
                    data = self.call_tool(tool_name, params.get("arguments"))
                    result = {
                        "content": [{
                            "type": "text",
                            "text": json.dumps(data, ensure_ascii=False, indent=2),
                        }],
                        "isError": False,
                    }
                except (ToolError, ValueError, ParseError, TypeError, OSError) as exc:
                    result = {
                        "content": [{
                            "type": "text",
                            "text": json.dumps({"error": str(exc)}, ensure_ascii=False),
                        }],
                        "isError": True,
                    }
            elif method == "resources/list":
                result = {
                    "resources": [
                        {
                            "uri": "board-agent://knowledge/catalog",
                            "name": "PCB/PCBA 68-Fault Knowledge Catalog",
                            "description": "内置 68 条结构化 PCB/PCBA 故障知识库目录与领域分布",
                            "mimeType": "application/json",
                        },
                        {
                            "uri": "board-agent://session/overview",
                            "name": "Current Diagnosis Session Overview",
                            "description": "当前 MCP 会话已加载的 EDA 工程板卡与证据列表",
                            "mimeType": "application/json",
                        },
                    ]
                }
            elif method == "resources/read":
                uri = params.get("uri")
                if not isinstance(uri, str) or not uri:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32602, "message": "Missing resource uri"},
                    }
                try:
                    content = self.read_resource(uri)
                except ValueError as exc:
                    return {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32002, "message": str(exc)},
                    }
                result = {"contents": [content]}
            else:
                if is_notification:
                    return None
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32601, "message": f"Method not found: {method}"},
                }
        except Exception as exc:  # noqa: BLE001
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32603, "message": str(exc)},
            }

        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _read_message(stream) -> tuple[dict | None, str, dict | None]:
    """Read one JSON-RPC message (newline-delimited OR Content-Length framed).

    Returns ``(message, framing, error_response)``.  ``message is None`` with
    ``error_response is None`` signals EOF.
    """
    while True:
        raw_line = stream.readline()
        if not raw_line:
            return None, "line", None
        line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, bytes) else raw_line
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("content-length:"):
            try:
                length = int(stripped.split(":", 1)[1].strip())
            except ValueError:
                return None, "lsp", {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": "Invalid Content-Length header"},
                }
            # Consume remaining headers up to blank line.
            while True:
                hdr = stream.readline()
                if not hdr:
                    return None, "lsp", None
                hdr_s = hdr.decode("utf-8", errors="replace") if isinstance(hdr, bytes) else hdr
                if hdr_s in ("\r\n", "\n", ""):
                    break
            body = stream.read(length)
            body_text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
            try:
                return json.loads(body_text), "lsp", None
            except json.JSONDecodeError as exc:
                return None, "lsp", {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
        try:
            return json.loads(stripped), "line", None
        except json.JSONDecodeError as exc:
            return None, "line", {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }


def _write_message(stream, response: dict, framing: str) -> None:
    payload = json.dumps(response, ensure_ascii=False, separators=(",", ":"))
    encoded = payload.encode("utf-8")
    if framing == "lsp":
        frame_bytes = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii") + encoded
    else:
        frame_bytes = encoded + b"\n"
    if hasattr(stream, "buffer"):
        stream.buffer.write(frame_bytes)
        stream.buffer.flush()
    elif isinstance(stream, io.TextIOBase):
        stream.write(frame_bytes.decode("utf-8"))
        stream.flush()
    else:
        stream.write(frame_bytes)
        stream.flush()


def serve(server: BoardAgentMcpServer, in_stream=None, out_stream=None) -> int:
    in_s = in_stream if in_stream is not None else sys.stdin.buffer
    out_s = out_stream if out_stream is not None else sys.stdout.buffer
    while True:
        msg, framing, parse_err = _read_message(in_s)
        if parse_err is not None:
            _write_message(out_s, parse_err, framing)
            continue
        if msg is None:
            return 0
        resp = server.handle_message(msg)
        if resp is not None:
            _write_message(out_s, resp, framing)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Board Agent 只读硬件诊断 MCP Server (JSON-RPC 2.0 over stdio)"
    )
    parser.add_argument("--project", type=str, action="append", default=[],
                        help="启动时预加载的嘉立创 EDA 工程路径（可重复）")
    parser.add_argument("--evidence", type=str, action="append", default=[],
                        help="启动时预加载的波形 CSV / 固件 / 板照路径（可重复）")
    parser.add_argument("--root", type=Path, default=None,
                        help="可选：限定允许读取文件的根目录（防止越权读取）")
    args = parser.parse_args(argv)

    server = BoardAgentMcpServer(allowed_root=args.root)
    try:
        for idx, proj in enumerate(args.project):
            server.load_eda_project(proj, merge=(idx > 0))
        for ev in args.evidence:
            server.load_evidence_file(ev)
        return serve(server)
    except (ValueError, ParseError, OSError) as exc:
        print(f"[board-agent-mcp] 启动失败：{exc}", file=sys.stderr)
        return 1
    finally:
        server.close()


if __name__ == "__main__":
    raise SystemExit(main())
