"""Zero-dependency Model Context Protocol (MCP) server for Board Agent.

Exposes Board Agent's deterministic read-only hardware diagnosis tools (JLCEDA
project parser, net topology tracer, schematic/PCB consistency checker,
oscilloscope/logic-analyzer waveform & I2C analyzer, firmware pin-mux checker,
image ROI cropper, and the 68-fault PCB/PCBA knowledge base) over standard
MCP JSON-RPC 2.0 stdio transport using only the Python standard library.

Run directly with::

    python -X utf8 -m board_agent.mcp_server
    python -X utf8 -m board_agent.mcp_server --project path/to/board.epro
    python -X utf8 -m board_agent.mcp_server --root path/to/workspace
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

from . import __version__
from ._console import configure_console
from .eda_parser import DESIGN_SUFFIXES, BoardIR, ParseError, parse_files
from .evidence import (
    TIME_ALIASES,
    VALUE_ALIASES,
    normalize_time_unit,
    normalize_value_unit,
    summarize_wave,
)
from .knowledge import load_catalog
from .tools import TOOL_NAMES, TOOL_SCHEMAS, EvidenceStore, ToolBox, ToolError

SERVER_NAME = "board-agent"
SERVER_VERSION = __version__
SUPPORTED_PROTOCOLS = ("2025-03-26", "2024-11-05")

MAX_FILE_BYTES = 48 * 1024 * 1024
MAX_PROJECT_FILES = 160
MAX_SESSION_BYTES = 128 * 1024 * 1024
MAX_SESSION_EVIDENCE = 64
MAX_RPC_BYTES = 16 * 1024 * 1024
MAX_HEADER_LINE_BYTES = 8192
MAX_HEADER_COUNT = 32

DESIGN_EXTS = {".epro", ".epro2", ".eprj3", ".esch", ".esch2", ".epcb", ".epcb2", ".esym", ".efoo", ".zip"}
ARCHIVE_EXTS = {".epro", ".epro2", ".zip"}
FIRMWARE_EXTS = {".ioc", ".c", ".h", ".cpp", ".hpp", ".ino", ".ld", ".txt", ".dts", ".dtsi", ".conf", ".ini"}
RUNTIME_LOG_EXTS = {".log", ".jsonl"}
CRASH_DUMP_EXTS = {".crash", ".dump"}
SYMBOL_MAP_EXTS = {".map", ".elf", ".axf"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp"}
FILE_BACKED_TOOLS = {"analyze_waveform", "parse_firmware_config", "inspect_image_roi", "analyze_runtime"}

READ_ONLY_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_EOF = object()


def _require_str(value, field: str, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串。")
    text = value.strip()
    if not allow_empty and not text:
        raise ValueError(f"{field} 必须是非空字符串。")
    return text


def _detect_evidence_kind(path: Path) -> str:
    ext = path.suffix.lower()
    name_low = path.name.lower()
    if name_low.endswith(".snapshot.json"):
        return "register_snapshot"
    if name_low == "sdkconfig":
        return "firmware"
    if ext == ".csv":
        return "csv"
    if ext == ".jsonl":
        return "runtime_trace"
    if ext == ".log":
        return "runtime_log"
    if ext in CRASH_DUMP_EXTS:
        return "crash_dump"
    if ext in SYMBOL_MAP_EXTS:
        return "symbol_map"
    if ext in FIRMWARE_EXTS:
        return "firmware"
    if ext in IMAGE_EXTS:
        return "image"
    raise ValueError(
        f"不支持的证据文件类型 {ext or '(无扩展名)'}；支持波形 .csv、多平台固件/链接脚本 .ioc/.c/.h/.cpp/.hpp/.ino/.ld/.dts/.dtsi/.conf/.ini/sdkconfig/.txt、"
        "运行日志/崩溃 .log/.jsonl/.crash/.dump/.snapshot.json、链接文件 .map/.elf/.axf 或板照 .png/.jpg/.webp。"
    )


def _assert_kind_extension_compatible(path: Path, resolved_kind: str) -> None:
    """Prevent explicit kind overrides from reading arbitrary disallowed file types."""
    ext = path.suffix.lower()
    name_low = path.name.lower()
    allowed_by_kind = {
        "csv": {".csv"},
        "firmware": FIRMWARE_EXTS,
        "runtime_log": RUNTIME_LOG_EXTS | CRASH_DUMP_EXTS | {".txt"},
        "runtime_trace": {".jsonl", ".log", ".txt"},
        "crash_dump": CRASH_DUMP_EXTS | {".log", ".txt"},
        "register_snapshot": {".json"},
        "symbol_map": SYMBOL_MAP_EXTS,
        "image": IMAGE_EXTS,
    }
    allowed = allowed_by_kind.get(resolved_kind)
    if allowed is None:
        raise ValueError(f"不支持的证据类型：{resolved_kind}")
    if resolved_kind == "register_snapshot" and not (name_low.endswith(".snapshot.json") or ext == ".json"):
        raise ValueError(f"文件 {path.name} 扩展名与 register_snapshot 不兼容。")
    if resolved_kind == "firmware" and name_low == "sdkconfig":
        return
    if ext not in allowed:
        raise ValueError(
            f"文件 {path.name}（扩展名 {ext or '无'}）与显式声明类型 {resolved_kind} 不兼容，已拒绝读取。"
        )


def _check_zip_budget(raw: bytes, label: str) -> None:
    """Enforce member count and decompressed byte budget on ZIP-backed containers."""
    if not zipfile.is_zipfile(io.BytesIO(raw)):
        return
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if len(infos) > MAX_PROJECT_FILES:
            raise ValueError(f"{label} 压缩包内文件数超过 {MAX_PROJECT_FILES} 上限。")
        total = 0
        for info in infos:
            total += info.file_size
            if info.file_size > MAX_FILE_BYTES or total > MAX_FILE_BYTES:
                raise ValueError(f"{label} 压缩包解压后超过 {MAX_FILE_BYTES // (1024 * 1024)} MiB 限制。")


def _unpack_design_zip(raw: bytes, label: str) -> list[tuple[str, bytes]]:
    """Safely extract supported EDA design files from a plain .zip archive."""
    if not zipfile.is_zipfile(io.BytesIO(raw)):
        raise ValueError(f"{label} 不是有效的 ZIP 压缩包。")
    out: list[tuple[str, bytes]] = []
    total = 0
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        infos = [info for info in zf.infolist() if not info.is_dir()]
        if len(infos) > MAX_PROJECT_FILES:
            raise ValueError(f"{label} 压缩包内文件数超过 {MAX_PROJECT_FILES} 上限。")
        for info in infos:
            parts = PurePosixPath(info.filename.replace("\\", "/")).parts
            if not parts or any(p in ("", ".", "..") or ":" in p for p in parts):
                continue
            name = parts[-1]
            ext = Path(name).suffix.lower()
            if ext not in DESIGN_SUFFIXES:
                continue
            if info.file_size > MAX_FILE_BYTES:
                raise ValueError(f"{label} 成员 {name} 解压后超过 48 MiB 限制。")
            data = zf.read(info)
            total += len(data)
            if total > MAX_FILE_BYTES:
                raise ValueError(f"{label} 解压后设计文件总大小超过 48 MiB 限制。")
            if ext in (".epro", ".epro2", ".eprj3"):
                _check_zip_budget(data, name)
            out.append((name, data))
    if not out:
        raise ValueError(f"{label} 中未找到受支持的嘉立创 EDA 设计文件（{sorted(DESIGN_SUFFIXES)}）。")
    return out


def _mcp_tool_definitions() -> list[dict]:
    """Build MCP tool list: 2 read-only loaders + 7 core ToolBox tools."""
    tools = [
        {
            "name": "load_eda_project",
            "description": (
                "加载嘉立创 EDA 专业版工程（.epro/.epro2/.eprj3/.esch2/.epcb2/.zip 或工程文件夹）到当前只读诊断会话，"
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
                        "description": "是否追加合并到已加载工程并重算原理图↔PCB联合索引（默认 false 替换当前工程）",
                    },
                },
                "required": ["path"],
            },
            "annotations": READ_ONLY_ANNOTATIONS,
        },
        {
            "name": "load_evidence_file",
            "description": (
                "向当前只读诊断会话注册一份测量证据文件（示波器/逻辑分析仪波形 .csv、多平台固件/链接脚本 .ioc/.c/.h/.cpp/.hpp/.ino/.ld/.dts/.dtsi/.conf/.ini/sdkconfig/.txt、"
                "运行日志/崩溃转储 .log/.jsonl/.crash/.dump/.snapshot.json、链接文件 .map/.elf/.axf 或板照 .png/.jpg/.webp），保存不可变哈希快照并返回分配的 evidence_id（如 E1）与结构摘要。"
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "证据文件路径"},
                    "kind": {
                        "type": "string",
                        "enum": ["auto", "csv", "firmware", "runtime_log", "runtime_trace", "crash_dump", "register_snapshot", "symbol_map", "image"],
                        "description": "证据类型，默认按扩展名自动判断",
                    },
                    "channel": {"type": "string", "description": "可选（CSV）：主通道列名"},
                    "secondary_channel": {
                        "type": "string",
                        "description": "可选（CSV I²C 双通道）：第二通道列名（必须与主通道及时间列不同）",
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
                    "secondary_unit": {
                        "type": "string",
                        "enum": ["V", "mV", "uV", "logic"],
                        "description": "可选（CSV I²C 双通道）：显式声明第二通道数值单位",
                    },
                    "task": {
                        "type": "string",
                        "enum": ["auto", "dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"],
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
        if schema["name"] in FILE_BACKED_TOOLS:
            params["properties"]["file_path"] = {
                "type": "string",
                "description": "可选：直接传本地文件路径自动注册并分析（与 evidence_id 互斥）",
            }
            if schema["name"] == "analyze_waveform":
                params["properties"]["time_unit"] = {
                    "type": "string",
                    "enum": ["s", "ms", "us", "ns"],
                    "description": "可选：显式声明本次分析的时间单位",
                }
                params["properties"]["unit"] = {
                    "type": "string",
                    "enum": ["V", "mV", "uV", "logic"],
                    "description": "可选：显式声明本次分析的主通道单位",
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
        self._project_files: list[tuple[str, bytes, str]] = []
        self._evidence_by_key: dict[tuple[str, str], str] = {}
        self._session_bytes = 0
        self._initialized = False

    def close(self):
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None

    def _assert_within_root(self, target: Path) -> Path:
        resolved = target.resolve()
        if self.allowed_root is not None:
            try:
                resolved.relative_to(self.allowed_root)
            except ValueError as exc:
                raise ValueError(
                    f"安全限制：拒绝访问允许根目录之外的路径（允许根目录：{self.allowed_root}）。"
                ) from exc
        return resolved

    def _resolve_path(self, raw_path: str) -> Path:
        text = _require_str(raw_path, "path")
        candidate = Path(text).expanduser()
        if not candidate.is_absolute() and self.allowed_root is not None:
            candidate = self.allowed_root / candidate
        resolved = self._assert_within_root(candidate)
        if not resolved.exists():
            raise ValueError(f"路径不存在：{resolved}")
        return resolved

    def _collect_project_files(self, resolved: Path) -> tuple[list[tuple[str, bytes, str]], str]:
        """Collect validated design files (enforcing root jail, budget, and safe ZIP unpack)."""
        collected: list[tuple[str, bytes, str]] = []
        if resolved.is_file():
            ext = resolved.suffix.lower()
            if ext not in DESIGN_EXTS:
                raise ValueError(
                    f"不支持的工程文件扩展名 {ext or '(无扩展名)'}；支持 {sorted(DESIGN_EXTS)}。"
                )
            if resolved.stat().st_size > MAX_FILE_BYTES:
                raise ValueError("工程文件超过 48 MiB 限制。")
            raw = resolved.read_bytes()
            if ext == ".zip":
                for name, data in _unpack_design_zip(raw, resolved.name):
                    collected.append((name, data, hashlib.sha256(data).hexdigest()))
            else:
                if ext in (".epro", ".epro2", ".eprj3"):
                    _check_zip_budget(raw, resolved.name)
                collected.append((resolved.name, raw, hashlib.sha256(raw).hexdigest()))
            return collected, hashlib.sha256(raw).hexdigest()

        # Directory mode: validate every entry's resolved target against allowed_root
        # so symlinks inside the project directory can never escape the sandbox.
        total_bytes = 0
        file_count = 0
        dir_digest = hashlib.sha256()
        for entry in sorted(resolved.rglob("*")):
            real_entry = self._assert_within_root(entry)
            if not real_entry.is_file():
                continue
            ext = real_entry.suffix.lower()
            if ext not in DESIGN_SUFFIXES:
                continue
            file_count += 1
            if file_count > MAX_PROJECT_FILES:
                raise ValueError(f"工程目录设计文件数量超过 {MAX_PROJECT_FILES} 上限。")
            size = real_entry.stat().st_size
            if size > MAX_FILE_BYTES or total_bytes + size > MAX_FILE_BYTES:
                raise ValueError("工程目录设计文件总大小超过 48 MiB 限制。")
            data = real_entry.read_bytes()
            if ext in (".epro", ".epro2", ".eprj3"):
                _check_zip_budget(data, real_entry.name)
            total_bytes += len(data)
            sha = hashlib.sha256(data).hexdigest()
            rel = entry.relative_to(resolved).as_posix().encode("utf-8")
            dir_digest.update(rel + b"\0" + bytes.fromhex(sha))
            collected.append((real_entry.name, data, sha))
        if not collected:
            raise ValueError(f"{resolved} 中没有可读的嘉立创 EDA 设计文件。")
        return collected, dir_digest.hexdigest()

    def _rebuild_toolbox(self, ir: BoardIR | None):
        verified = set(self.toolbox.verified_evidence)
        modes = dict(self.toolbox.verified_waveform_modes)
        tb = ToolBox(ir=ir, store=self.store, workspace=self.workspace)
        tb.verified_evidence = verified
        tb.verified_waveform_modes = modes
        return tb

    def load_eda_project(self, path: str, merge: bool = False) -> dict:
        if not isinstance(merge, bool):
            raise ValueError("merge 必须是布尔值。")
        resolved = self._resolve_path(path)
        incoming, digest = self._collect_project_files(resolved)

        # Build combined file list and parse in locals FIRST so failures never mutate session state.
        if merge and self._project_files:
            seen_pairs = {(name, sha) for name, _, sha in self._project_files}
            combined = list(self._project_files)
            for item in incoming:
                key = (item[0], item[2])
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    combined.append(item)
            if len(combined) > MAX_PROJECT_FILES:
                raise ValueError(f"合并后设计文件数超过 {MAX_PROJECT_FILES} 上限。")
            if sum(len(b) for _, b, _ in combined) > MAX_SESSION_BYTES:
                raise ValueError("合并后工程总大小超过会话内存预算。")
        else:
            combined = incoming

        parsed_ir = parse_files([(name, data) for name, data, _ in combined])
        if not parsed_ir.documents:
            raise ValueError(f"{resolved.name} 未解析出任何有效原理图或 PCB 文档。")

        new_tb = self._rebuild_toolbox(parsed_ir)
        record = {
            "path": str(resolved),
            "name": resolved.name,
            "sha256": digest,
            "boards": parsed_ir.board_names(),
            "design_files": len(incoming),
        }
        # Commit atomically only after full parsing succeeds.
        self.ir = parsed_ir
        self.toolbox = new_tb
        self._project_files = combined
        if merge:
            if not any(p["sha256"] == digest and p["path"] == str(resolved) for p in self._loaded_projects):
                self._loaded_projects.append(record)
        else:
            self._loaded_projects = [record]

        return {
            "loaded": record,
            "overview": self.ir.overview(),
            "cross_board": self.ir.cross_board(),
            "warnings": list(self.ir.warnings),
        }

    def _validate_csv_spec_args(self, channel=None, secondary_channel=None,
                                time_unit=None, unit=None, secondary_unit=None,
                                task="auto", point=None) -> dict:
        spec: dict = {}
        if channel is not None:
            spec["channel"] = _require_str(channel, "channel")
        if secondary_channel is not None:
            sec = _require_str(secondary_channel, "secondary_channel")
            if spec.get("channel") and sec == spec["channel"]:
                raise ValueError(f"secondary_channel 不能与 channel（{sec}）相同。")
            spec["secondary_channel"] = sec
        if time_unit is not None:
            tu = _require_str(time_unit, "time_unit")
            nt = normalize_time_unit(tu)
            if str(nt).lower() not in TIME_ALIASES:
                raise ValueError(f"不支持的时间单位：{time_unit}")
            spec["time_unit"] = TIME_ALIASES[str(nt).lower()]
        if unit is not None:
            vu = _require_str(unit, "unit")
            nv = normalize_value_unit(vu)
            if str(nv).lower() not in VALUE_ALIASES:
                raise ValueError(f"不支持的数值单位：{unit}")
            spec["unit"] = VALUE_ALIASES[str(nv).lower()]
        if secondary_unit is not None:
            su = _require_str(secondary_unit, "secondary_unit")
            nsu = normalize_value_unit(su)
            if str(nsu).lower() not in VALUE_ALIASES:
                raise ValueError(f"不支持的第二通道单位：{secondary_unit}")
            spec["secondary_unit"] = VALUE_ALIASES[str(nsu).lower()]
        if task is not None:
            tk = _require_str(task, "task")
            if tk not in ("auto", "dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"):
                raise ValueError(f"不支持的波形分析模式：{task}")
            if tk != "auto":
                spec["task"] = tk
        if point is not None:
            spec["point"] = _require_str(point, "point")
        return spec

    def load_evidence_file(self, path: str, kind: str = "auto",
                           channel: str | None = None,
                           secondary_channel: str | None = None,
                           time_unit: str | None = None,
                           unit: str | None = None,
                           secondary_unit: str | None = None,
                           task: str = "auto",
                           point: str | None = None) -> dict:
        resolved = self._resolve_path(path)
        if not resolved.is_file():
            raise ValueError(f"证据路径必须是文件：{resolved}")
        size = resolved.stat().st_size
        if size > MAX_FILE_BYTES:
            raise ValueError("证据文件超过 48 MiB 限制。")
        kind_s = _require_str(kind, "kind")
        resolved_kind = _detect_evidence_kind(resolved) if kind_s == "auto" else kind_s
        if resolved_kind not in ("csv", "firmware", "runtime_log", "runtime_trace", "crash_dump", "register_snapshot", "symbol_map", "image"):
            raise ValueError(f"不支持的证据类型：{resolved_kind}")
        _assert_kind_extension_compatible(resolved, resolved_kind)

        spec = (
            self._validate_csv_spec_args(
                channel=channel, secondary_channel=secondary_channel,
                time_unit=time_unit, unit=unit, secondary_unit=secondary_unit,
                task=task, point=point,
            )
            if resolved_kind == "csv" else {}
        )
        raw = resolved.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()

        # Pre-validate CSV before allocating any ID or mutating session state.
        wave_info = summarize_wave(raw, spec) if resolved_kind == "csv" else None

        # Deduplicate identical content snapshots in the same session to cap memory growth.
        dedup_key = (digest, resolved_kind)
        if dedup_key in self._evidence_by_key:
            existing_id = self._evidence_by_key[dedup_key]
            existing = self.store.get(existing_id)
            if spec:
                existing["spec"] = {**(existing.get("spec") or {}), **spec}
                # Invalidate cached waveform analyses when CSV spec overrides change.
                self.toolbox.waveform_analyses.pop(existing_id, None)
                self.toolbox.verified_waveform_modes.pop(existing_id, None)
                self.toolbox.verified_evidence.discard(existing_id)
            out = {
                "evidence_id": existing_id,
                "name": existing["name"],
                "kind": resolved_kind,
                "sha256": digest,
                "reused": True,
            }
            if wave_info is not None:
                existing["detail"] = wave_info
                out["wave_preview"] = wave_info
            return out

        if len(self.store.items) >= MAX_SESSION_EVIDENCE:
            raise ValueError(f"当前 MCP 会话证据数已达上限（{MAX_SESSION_EVIDENCE}）。")
        if self._session_bytes + len(raw) > MAX_SESSION_BYTES:
            raise ValueError("当前 MCP 会话累计证据大小已达 128 MiB 上限。")

        # Persist an immutable hash-addressed blob copy in temp workspace so
        # subsequent analyses never re-read a mutable external path.
        blobs_dir = self.workspace / "blobs"
        blobs_dir.mkdir(parents=True, exist_ok=True)
        blob_path = blobs_dir / f"{digest}{resolved.suffix.lower() or '.bin'}"
        if not blob_path.exists():
            blob_path.write_bytes(raw)

        eid = f"E{self._next_id}"
        self._next_id += 1
        item: dict = {
            "id": eid,
            "name": resolved.name,
            "kind": resolved_kind,
            "path": str(blob_path),
            "raw": raw,
            "sha256": digest,
            "spec": spec,
        }
        summary: dict = {"evidence_id": eid, "name": resolved.name,
                         "kind": resolved_kind, "sha256": digest}
        if wave_info is not None:
            item["detail"] = wave_info
            item["summary"] = (
                f"{resolved.name} · {wave_info['samples']} 点"
                + (f" · {wave_info['instrument_format']}" if wave_info.get("instrument_format") else "")
            )
            summary["wave_preview"] = wave_info
        else:
            item["summary"] = f"{resolved.name} ({len(raw)} bytes)"

        self.store.add(item)
        self._evidence_by_key[dedup_key] = eid
        self._session_bytes += len(raw)
        return summary

    def _rollback_evidence(self, eid: str) -> None:
        item = self.store.items.pop(eid, None)
        if item is not None:
            self._session_bytes = max(0, self._session_bytes - len(item.get("raw") or b""))
            key = (item.get("sha256", ""), item.get("kind", ""))
            if self._evidence_by_key.get(key) == eid:
                self._evidence_by_key.pop(key, None)

    def call_tool(self, name: str, arguments: dict | None) -> tuple[dict, list[dict]]:
        """Execute a tool and return ``(json_payload, extra_mcp_content_blocks)``."""
        args = {} if arguments is None else arguments
        if not isinstance(args, dict):
            raise ValueError("tools/call 的 arguments 必须是 JSON 对象。")
        if name == "load_eda_project":
            allowed_keys = {"path", "merge"}
            extra = set(args) - allowed_keys
            if extra:
                raise ValueError(f"load_eda_project 存在未知参数：{sorted(extra)}")
            if "path" not in args:
                raise ValueError("load_eda_project 缺少必填参数 path。")
            return self.load_eda_project(**args), []
        if name == "load_evidence_file":
            allowed_keys = {"path", "kind", "channel", "secondary_channel",
                            "time_unit", "unit", "secondary_unit", "task", "point"}
            extra = set(args) - allowed_keys
            if extra:
                raise ValueError(f"load_evidence_file 存在未知参数：{sorted(extra)}")
            if "path" not in args:
                raise ValueError("load_evidence_file 缺少必填参数 path。")
            return self.load_evidence_file(**args), []
        if name not in TOOL_NAMES:
            raise ValueError(f"未知工具：{name}")

        call_args = dict(args)
        has_file_path = "file_path" in call_args and call_args["file_path"] is not None
        has_eid = "evidence_id" in call_args and call_args["evidence_id"] is not None

        if name not in FILE_BACKED_TOOLS:
            if has_file_path:
                raise ValueError(f"工具 {name} 不支持 file_path 参数。")
            return self.toolbox.call(name, call_args), []

        if has_file_path and has_eid:
            raise ValueError("file_path 与 evidence_id 不能同时提供，请二选一。")
        if name != "analyze_runtime" and not has_file_path and not has_eid:
            raise ValueError(f"工具 {name} 必须提供 evidence_id 或 file_path。")

        file_path = call_args.pop("file_path", None)
        t_unit = call_args.pop("time_unit", None)
        v_unit = call_args.pop("unit", None)
        if name != "analyze_waveform" and (t_unit is not None or v_unit is not None):
            raise ValueError(f"工具 {name} 不支持 time_unit / unit 参数。")

        # Validate temporary unit overrides before touching session state.
        override_spec = {}
        if name == "analyze_waveform" and (t_unit is not None or v_unit is not None):
            override_spec = self._validate_csv_spec_args(
                time_unit=t_unit, unit=v_unit,
                secondary_unit=call_args.get("secondary_unit"),
                task=call_args.get("task") or "auto",
            )

        newly_loaded_id = None
        if file_path is not None:
            expected_kind = {
                "analyze_waveform": "csv",
                "parse_firmware_config": "firmware",
                "inspect_image_roi": "image",
                "analyze_runtime": "auto",
            }[name]
            loaded = self.load_evidence_file(
                file_path,
                kind=expected_kind,
                channel=call_args.get("channel") if name == "analyze_waveform" else None,
                secondary_channel=call_args.get("secondary_channel") if name == "analyze_waveform" else None,
                time_unit=t_unit if name == "analyze_waveform" else None,
                unit=v_unit if name == "analyze_waveform" else None,
                secondary_unit=call_args.get("secondary_unit") if name == "analyze_waveform" else None,
                task=(call_args.get("task") or "auto") if name == "analyze_waveform" else "auto",
            )
            call_args["evidence_id"] = loaded["evidence_id"]
            if not loaded.get("reused"):
                newly_loaded_id = loaded["evidence_id"]

        # Apply call-scoped unit override on existing evidence without mutating persisted spec.
        item = None
        saved_spec = None
        if name == "analyze_waveform" and override_spec and file_path is None:
            item = self.store.get(call_args["evidence_id"])
            saved_spec = dict(item.get("spec") or {})
            temp_spec = dict(saved_spec)
            for k in ("time_unit", "unit", "secondary_unit"):
                if k in override_spec:
                    temp_spec[k] = override_spec[k]
            item["spec"] = temp_spec

        try:
            result = self.toolbox.call(name, call_args)
        except Exception:
            if newly_loaded_id is not None:
                self._rollback_evidence(newly_loaded_id)
            raise
        finally:
            if item is not None and saved_spec is not None:
                item["spec"] = saved_spec

        extra_blocks: list[dict] = []
        if name == "inspect_image_roi" and isinstance(result, dict) and result.get("evidence_id"):
            roi_item = self.store.items.get(result["evidence_id"])
            roi_raw = roi_item.get("raw") if roi_item else None
            if roi_raw:
                extra_blocks.append({
                    "type": "image",
                    "data": base64.b64encode(roi_raw).decode("ascii"),
                    "mimeType": "image/jpeg",
                })
        return result, extra_blocks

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

    def _error(self, req_id, code: int, message: str, is_notification: bool) -> dict | None:
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}

    def handle_message(self, message) -> dict | list | None:
        """Process one decoded JSON-RPC 2.0 request, notification, or batch.

        Returns a JSON-RPC response dict (or list for batch), or ``None`` when
        only notifications were received.
        """
        if isinstance(message, list):
            if not message:
                return {"jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "Empty batch request"}}
            responses = []
            for item in message:
                resp = self.handle_message(item)
                if resp is not None:
                    responses.append(resp)
            return responses if responses else None

        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": message.get("id") if isinstance(message, dict) else None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
            }

        is_notification = "id" not in message
        req_id = message.get("id")
        if not is_notification and req_id is not None and not isinstance(req_id, (str, int)):
            return self._error(None, -32600, "Invalid request id", False)
        if isinstance(req_id, bool):
            return self._error(None, -32600, "Invalid request id", False)

        method = message.get("method")
        if not isinstance(method, str) or not method:
            return self._error(req_id, -32600, "Missing method", is_notification)

        if "params" in message and message["params"] is not None:
            if not isinstance(message["params"], dict):
                return self._error(req_id, -32602, "params must be a JSON object", is_notification)
            params = message["params"]
        else:
            params = {}

        if method.startswith("notifications/"):
            if not is_notification:
                return self._error(req_id, -32601, f"Notifications must not include id: {method}", False)
            if method == "notifications/initialized":
                self._initialized = True
            return None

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
                    return self._error(req_id, -32602, "Missing tool name", is_notification)
                try:
                    data, extra_blocks = self.call_tool(tool_name, params.get("arguments"))
                    content = [{
                        "type": "text",
                        "text": json.dumps(data, ensure_ascii=False, indent=2),
                    }]
                    content.extend(extra_blocks)
                    result = {"content": content, "isError": False}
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
                    return self._error(req_id, -32602, "Missing resource uri", is_notification)
                try:
                    content = self.read_resource(uri)
                except ValueError as exc:
                    return self._error(req_id, -32002, str(exc), is_notification)
                result = {"contents": [content]}
            else:
                return self._error(req_id, -32601, f"Method not found: {method}", is_notification)
        except Exception as exc:  # noqa: BLE001
            return self._error(req_id, -32603, str(exc), is_notification)

        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _read_exact(stream, length: int) -> bytes | str | None:
    """Read exactly ``length`` bytes/chars from stream, returning None on premature EOF."""
    chunks = []
    remaining = length
    is_bytes = None
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        if is_bytes is None:
            is_bytes = isinstance(chunk, (bytes, bytearray))
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks) if is_bytes else "".join(chunks)


def _read_message(stream) -> tuple[object, str, dict | None]:
    """Read one JSON-RPC message (newline-delimited OR Content-Length framed).

    Returns ``(message, framing, error_response)``.  ``message is _EOF`` signals EOF.
    """
    while True:
        raw_line = stream.readline(MAX_RPC_BYTES + 1)
        if not raw_line:
            return _EOF, "line", None
        if len(raw_line) > MAX_RPC_BYTES:
            # Drain remainder of oversized line so framing stays aligned.
            while raw_line and not (
                raw_line.endswith(b"\n") if isinstance(raw_line, (bytes, bytearray)) else raw_line.endswith("\n")
            ):
                raw_line = stream.readline(MAX_RPC_BYTES)
            return None, "line", {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "Message exceeds maximum frame size"},
            }
        line = raw_line.decode("utf-8", errors="replace") if isinstance(raw_line, (bytes, bytearray)) else raw_line
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower().startswith("content-length:"):
            try:
                length = int(stripped.split(":", 1)[1].strip())
            except ValueError:
                length = -1
            # Consume remaining headers up to blank line (bounded to avoid DoS).
            hdr_count = 0
            while True:
                hdr = stream.readline(MAX_HEADER_LINE_BYTES + 1)
                if not hdr:
                    return _EOF, "lsp", None
                hdr_count += 1
                hdr_s = hdr.decode("utf-8", errors="replace") if isinstance(hdr, (bytes, bytearray)) else hdr
                if hdr_s in ("\r\n", "\n", ""):
                    break
                if hdr_count > MAX_HEADER_COUNT:
                    return None, "lsp", {
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "Too many headers"},
                    }
            if length <= 0 or length > MAX_RPC_BYTES:
                return None, "lsp", {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": f"Invalid Content-Length: {length}"},
                }
            body = _read_exact(stream, length)
            if body is None:
                return _EOF, "lsp", None
            body_text = body.decode("utf-8", errors="replace") if isinstance(body, (bytes, bytearray)) else body
            try:
                return json.loads(body_text), "lsp", None
            except (json.JSONDecodeError, RecursionError, ValueError) as exc:
                return None, "lsp", {
                    "jsonrpc": "2.0", "id": None,
                    "error": {"code": -32700, "message": f"Parse error: {exc}"},
                }
        try:
            return json.loads(stripped), "line", None
        except (json.JSONDecodeError, RecursionError, ValueError) as exc:
            return None, "line", {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }


def _write_message(stream, response: dict | list, framing: str) -> None:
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
        if msg is _EOF:
            return 0
        resp = server.handle_message(msg)
        if resp is not None:
            _write_message(out_s, resp, framing)


def main(argv: list[str] | None = None) -> int:
    configure_console()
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
