"""Nine strictly read-only, deterministic hardware & software analysis tools.

The same toolbox is used by the CLI, the web desk, the MCP server and the agent
tool loop, so a number or finding produced in one surface is by construction
identical in the others.

No tool can execute shell commands, compile/run firmware, write to the project,
or reach the network.  The single exception to "read-only" is
:meth:`ToolBox.inspect_image_roi`, which registers a new *evidence* sub-item
inside the current session folder — it never mutates any user file.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import re
from pathlib import Path

from .eda_parser import (GROUND_NET, POWER_NODES, SUPPLY_RAIL_NET,
                         AmbiguousDesignator, net_topology, decoupling_hints,
                         pcb_connectivity_hints, similar_net_candidates)
from .acquisition import flags as capture_flags
from .evidence import capture, infer_time_unit, infer_value_unit, parse_csv_table
from .firmware import (
    FUNCTION_TOKENS,
    PIN_TOKEN,
    decode_text as _decode_text,
    parse_firmware,
    read_firmware_snippet,
    strip_comments_preserve_lines as _strip_comments,
    uart_instance_key,
    uart_instance_label,
)
from .knowledge import lookup_fault_knowledge as _lookup_fault_knowledge
from .runtime import analyze_runtime_evidence, parse_symbol_map
from .software_rules import cross_check as _run_cross_check

READ_ONLY_NOTE = "所有工具只读：不得执行命令、编译/运行固件、写入工程文件或访问网络。"

FIRMWARE_SUFFIXES = {".ioc", ".c", ".h", ".cpp", ".hpp", ".txt"}
RUNTIME_LOG_SUFFIXES = {".log", ".jsonl", ".crash", ".dump"}
I2C_NET = re.compile(r"(?:^|[_-])(?:I2C\d*_|IIC\d*_)?(SDA|SCL)(?:$|[_-])", re.I)
CONTROL_NET = re.compile(r"^(?:EN|ENABLE|CE|SHDN|NRST|NRESET|RESET|RST|BOOT0|BOOT1)$", re.I)
CRITICAL_DNP_NET = re.compile(
    r"(?:VIN|VOUT|3V3|5V|VCC|VDD|VBUS|EN|NRST|RESET|BOOT|OSC|XTAL|CLK|SDA|SCL|TX|RX|SWD|FB)",
    re.I,
)


class ToolError(ValueError):
    """A tool refused the request; the message is safe to show to the model."""


class EvidenceStore:
    """In-memory evidence table for one round."""

    def __init__(self):
        self.items: dict[str, dict] = {}

    def add(self, item: dict):
        self.items[item["id"]] = item
        return item

    def get(self, evidence_id: str) -> dict:
        if evidence_id not in self.items:
            raise ToolError(f"证据 {evidence_id} 不存在；可用：{sorted(self.items)}")
        return self.items[evidence_id]

    def ids(self):
        return set(self.items)

    def cards(self):
        out = []
        for i in self.items.values():
            card = {"id": i["id"], "name": i["name"], "sha256": i.get("sha256", ""),
                    "kind": i.get("kind", "")}
            if i.get("measurement_id"):
                card["measurement_id"] = i["measurement_id"]
            if i.get("verified") is not None:
                card["verified"] = bool(i["verified"])
            if i.get("stale"):
                card["stale"] = True
            if i.get("kind") == "csv" and isinstance(i.get("detail"), dict):
                card["detail"] = {
                    "channels": i["detail"].get("channels") or [],
                    "missing_units": i["detail"].get("missing_units") or [],
                    "time_column": i["detail"].get("time_column"),
                }
            out.append(card)
        return out


class ToolBox:
    def __init__(self, ir=None, store=None, workspace=None):
        self.ir = ir
        self.as_built = []
        self.store = store or EvidenceStore()
        self.workspace = Path(workspace) if workspace else None
        self.verified_evidence: set[str] = {
            item["id"] for item in self.store.items.values()
            if item.get("kind") in ("measured", "retest") and item.get("verified") is True
        }
        self.verified_waveform_modes: dict[str, set[tuple[str, str]]] = {}
        self.waveform_analyses: dict[str, dict] = {}
        self.firmware_analyses: dict[str, dict] = {}
        self._headers = None
        self._headers_key = None
        self.runtime_analyses: dict[str, dict] = {}
        self._runtime_cache_sig: dict[str, tuple] = {}
        self.symbol_maps: dict[str, dict] = {}
        self.cross_check_findings: list[dict] = []
        self.verified_facts: dict[str, dict] = {}
        self._fact_counter = [0]

    def for_model(self):
        """Isolate a provider's mutable indexes and new ROI items from the local baseline."""
        store = EvidenceStore()
        store.items.update(self.store.items)
        other = ToolBox(ir=self.ir, store=store, workspace=self.workspace)
        other.as_built = self.as_built
        other._headers, other._headers_key = self._headers, self._headers_key
        # Analysis results and source byte strings are read-only. Only indexes mutate.
        for field in ("verified_evidence", "verified_waveform_modes", "waveform_analyses",
                      "firmware_analyses", "runtime_analyses", "_runtime_cache_sig",
                      "symbol_maps", "cross_check_findings", "verified_facts", "_fact_counter"):
            setattr(other, field, getattr(self, field).copy())
        return other

    def evidence_context(self) -> dict[str, dict]:
        """Return verified per-evidence analysis metadata for report validation."""
        ctx: dict[str, dict] = {}
        for eid, item in self.store.items.items():
            kind = item.get("kind", "text")
            detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
            entry: dict = {"kind": kind, "name": item.get("name", "")}
            if item.get("sha256"):
                entry["sha256"] = item["sha256"]
            if kind == "csv":
                modes = sorted(self.verified_waveform_modes.get(eid, ()))
                entry["tasks"] = sorted({task for _, task in modes if task})
                entry["channels"] = sorted({ch for ch, _ in modes if ch})
                analysis = self.waveform_analyses.get(eid) or {}
                for key in ("point", "baud", "frame", "bit_us", "mean_V", "vpp_mV"):
                    if analysis.get(key) is not None:
                        entry[key] = analysis[key]
                if analysis.get("supply_channels"):
                    entry["rails"] = list(analysis["supply_channels"])
                    entry["rail_values"] = {
                        rail: stats["mean_V"] for rail, stats in analysis["supply_channels"].items()
                        if stats.get("mean_V") is not None
                    }
            elif kind in ("firmware", "runtime_log", "runtime_trace", "crash_dump", "register_snapshot", "text"):
                raw = item.get("raw")
                if isinstance(raw, (bytes, bytearray)):
                    entry["line_count"] = len(_decode_text(bytes(raw)).splitlines())
                if eid in self.firmware_analyses:
                    fa = self.firmware_analyses[eid]
                    entry["line_count"] = fa.get("total_lines", entry.get("line_count", 0))
                    all_fns = fa.get("all_function_names")
                    entry["functions"] = list(all_fns) if isinstance(all_fns, list) else [f["name"] for f in fa.get("functions") or ()]
                elif eid in self.runtime_analyses:
                    entry["line_count"] = self.runtime_analyses[eid].get(
                        "total_lines", entry.get("line_count", 0)
                    )
            elif kind in ("measured", "retest"):
                entry["verified"] = bool(item.get("verified", False))
                for key in ("value_V", "value_A", "value_ohm", "receiver_baud", "rx_hex"):
                    if key in detail:
                        entry[key] = detail[key]
                if detail.get("metric"):
                    entry["metric"] = detail["metric"]
                if detail.get("metric") == "continuity":
                    entry["continuity"] = detail.get("value")
                if detail.get("point"):
                    entry["point"] = detail["point"]
                if detail.get("metric") == "uart_rx":
                    entry["has_receiver_baud"] = (
                        isinstance(detail.get("receiver_baud"), int)
                        and not isinstance(detail.get("receiver_baud"), bool)
                        and detail["receiver_baud"] > 0
                    )
                    entry["only_receiver_changed"] = detail.get("only_receiver_changed") is True
                    if detail.get("capture_sha256"):
                        entry["capture_sha256"] = detail["capture_sha256"]
                elif detail.get("metric") == "sw_retest":
                    entry["only_target_changed"] = detail.get("only_target_changed") is True
                    entry["passed"] = detail.get("passed") is True
                    if detail.get("capture_sha256"):
                        entry["capture_sha256"] = detail["capture_sha256"]
            ctx[eid] = entry
        eligible = [
            {
                "rule_id": f.get("rule_id"),
                "category": f.get("category"),
                "target": f.get("target"),
                "evidence_ids": list(f.get("evidence_ids") or ()),
                "fact_ids": list(f.get("fact_ids") or ()),
            }
            for f in self.cross_check_findings
            if f.get("eligible_for_confirmation") is True
        ]
        if eligible or self.verified_facts:
            ctx["__meta__"] = {
                "eligible_confirmations": eligible,
                "verified_fact_ids": sorted(self.verified_facts),
                "fact_sources": {key: list(f.get("evidence_ids") or ())
                                 for key, f in self.verified_facts.items()},
            }
        return ctx

    # ------------------------------------------------------------------ #
    # 1. query_components
    # ------------------------------------------------------------------ #
    def query_components(self, query="", designator=None, net=None, dnp_only=False):
        if self.ir is None:
            raise ToolError("本轮没有加载工程文件，无法查询器件。")
        needle = (query or "").strip().lower()
        out = []
        for comp in self.ir.components():
            if designator and (comp.ref or "").upper() != designator.upper():
                continue
            if net and net not in comp.pins.values() and \
                    net not in {p.get("net") for p in comp.pads.values()}:
                continue
            if dnp_only and not comp.dnp:
                continue
            haystack = " ".join(filter(None, [comp.ref, comp.value, comp.part,
                                              comp.footprint, json.dumps(comp.attrs,
                                                                         ensure_ascii=False)])).lower()
            if needle and needle not in haystack:
                continue
            entry = comp.as_dict()
            delta = next((e for e in self.as_built if e["target"].upper() == (comp.ref or "").upper()), None)
            if delta:
                entry["physical_override"] = delta
            entry["pcb_pads"] = {pin: {"net": pad.get("net"), "xy": pad.get("xy"),
                                       "pad_id": pad.get("pad_id")}
                                 for pin, pad in comp.pads.items()}
            # Ambiguous only means "more than one object with this designator in
            # the same board and the same domain".  A part that legitimately
            # appears once in the schematic and once on the PCB is not ambiguous.
            entry["ambiguous"] = sum(
                1 for other in self.ir.find(comp.ref or "")
                if other.board == comp.board and other.domain == comp.domain) > 1
            out.append(entry)
        if not out:
            return {"matches": [], "note": "没有符合条件的器件；不要据此断言器件不存在，"
                                           "请改用位号或网络名再查一次。"}
        return {"matches": out[:60], "total": len(out),
                "truncated": len(out) > 60}

    # ------------------------------------------------------------------ #
    # 2. trace_net_topology
    # ------------------------------------------------------------------ #
    def trace_net_topology(self, net_name, board=None):
        if self.ir is None:
            raise ToolError("本轮没有加载工程文件，无法追踪网络。")
        if not self.ir.net_exists(net_name):
            return {"net": net_name, "found": False,
                    "note": f"网络 {net_name} 不在本轮工程中；请先用 query_components 核对网名。"}
        if self.ir.cross_board():
            return {"net": net_name, "found": True, "cross_board": True,
                    "note": "本轮跨板，已禁止跨板联合断言，请按板分别上传。"}
        schematic, pcb = [], []
        unresolved = []
        matched_boards = set()
        for comp, pin, origin in self.ir.pins_on(net_name):
            if board and comp.board != board:
                continue
            matched_boards.add(comp.board)
            record = {"ref": comp.ref, "id": comp.id, "pin": pin, "origin": origin,
                      "board": comp.board, "document_uuid": comp.document_uuid}
            (schematic if origin == "sch" else pcb).append(record)
        for doc in self.ir.documents:
            if doc.domain not in ("SCH", "SCH_PAGE"):
                continue
            if board and (doc.identity or {}).get("board_name") != board:
                continue
            for comp in doc.components.values():
                for item in comp.unresolved_pins:
                    unresolved.append({"ref": comp.ref or comp.id, **item})
        routing = []
        for doc in self.ir.documents:
            if doc.domain != "PCB" or net_name not in doc.net_names():
                continue
            doc_board = (doc.identity or {}).get("board_name")
            if board and doc_board != board:
                continue
            matched_boards.add(doc_board)
            entry = net_topology(doc, net_name)
            entry["document_uuid"] = doc.uuid
            entry["board"] = doc_board
            entry["decoupling"] = [h for h in decoupling_hints(doc) if h["net"] == net_name]
            routing.append(entry)
        risks = []
        for entry in routing:
            if entry["via_count"] and not entry["vias"]:
                risks.append("存在换层过孔但未取到坐标")
            far = [h for h in entry["decoupling"] if h["risk"] == "far"]
            if far:
                risks.append(f"{len(far)} 个电源/开关引脚到最近去耦电容的距离超过几何提示值")
            missing_cap = [h for h in entry["decoupling"]
                           if h["risk"] == "none" and h.get("is_supply_rail")]
            if missing_cap:
                risks.append(f"{len(missing_cap)} 个 IC 供电脚未找到同网接地去耦电容")
            if entry.get("narrow_power_trace"):
                risks.append("该供电网络存在较细走线段，需核对电流与铜厚裕量（几何宽度线索）")
            if not entry["has_ground_reference"]:
                risks.append("未发现地铺铜线索，回流路径连续性无法从几何上确认")
            elif not entry.get("has_same_layer_ground_pour"):
                risks.append("走线所在层未发现同层地铺铜，需核对邻层参考地连续性")
        out = {"net": net_name, "found": True, "schematic_pins": schematic,
               "pcb_pads": pcb, "unresolved": unresolved, "routing": routing,
               "geometric_risks": risks,
               "boards_present": sorted(b for b in matched_boards if b),
               "note": "几何线索不是寄生参数仿真，不能由线长换算 L/C。"}
        if self.as_built:
            refs = {str(row["ref"]).upper() for row in schematic + pcb}
            relevant = [e for e in self.as_built if e["target"].upper() in refs | {net_name.upper()}
                        or e["kind"] == "jumper"]
            if relevant:
                out["physical_overrides"] = relevant
                out["physical_note"] = ("以上引脚和布线来自原图。拆件后该器件不参与实物电路，焊盘仍存在。"
                                        "飞线连接以实物核对为准，不能从原图推定改后通断。")
        if len(out["boards_present"]) > 1 and not board:
            out["multi_board_warning"] = (
                f"同一工程中 {net_name} 出现在多块板（{'、'.join(out['boards_present'])}），"
                "建议传入 board 参数按板分别追踪。")
        return out

    # ------------------------------------------------------------------ #
    # 3. check_design_consistency
    # ------------------------------------------------------------------ #
    def check_design_consistency(self):
        if self.ir is None:
            raise ToolError("本轮没有加载工程文件，无法做一致性核对。")
        result = {"cross_board": self.ir.cross_board(),
                  "boards": self.ir.board_names(), "per_board": []}
        for key, docs in self.ir.groups().items():
            board = key[1]
            sch = [c for d in docs if d.domain in ("SCH", "SCH_PAGE")
                   for c in d.components.values() if c.ref]
            pcb = [c for d in docs if d.domain == "PCB"
                   for c in d.components.values() if c.ref]
            sch_refs = {}
            for comp in sch:
                sch_refs.setdefault(comp.ref, []).append(comp)
            pcb_refs = {}
            for comp in pcb:
                pcb_refs.setdefault(comp.ref, []).append(comp)
            only_sch = sorted(set(sch_refs) - set(pcb_refs))
            only_pcb = sorted(set(pcb_refs) - set(sch_refs))
            mismatches = []
            pin_side_missing = []
            for ref in sorted(set(sch_refs) & set(pcb_refs)):
                if len(sch_refs[ref]) != 1 or len(pcb_refs[ref]) != 1:
                    continue
                s, p = sch_refs[ref][0], pcb_refs[ref][0]
                for pin in sorted(set(s.pins) | set(p.pads)):
                    net = s.pins.get(pin)
                    pad_net = (p.pads.get(pin) or {}).get("net")
                    if net and pad_net and net != pad_net:
                        mismatches.append({"ref": ref, "pin": pin,
                                           "schematic_net": net, "pcb_net": pad_net,
                                           "document_uuid": p.document_uuid,
                                           "board": p.board})
                    elif net and not pad_net and pin in p.pads:
                        pin_side_missing.append({
                            "ref": ref, "pin": pin, "schematic_net": net,
                            "pcb_net": None, "document_uuid": p.document_uuid,
                            "board": p.board,
                        })
            dnp = sorted({c.ref for c in sch + pcb if c.dnp})
            not_in_bom = sorted({c.ref for c in sch + pcb if not c.in_bom})
            ambiguous = sorted(
                {r for r, v in sch_refs.items() if len(v) > 1}
                | {r for r, v in pcb_refs.items() if len(v) > 1}
            )
            pin_counts = {}
            all_board_comps = pcb or sch
            for comp in all_board_comps:
                if comp.pads:
                    for pin, pad in comp.pads.items():
                        if pad.get("net"):
                            pin_counts.setdefault(pad["net"], []).append(f"{comp.ref}-{pin}")
                else:
                    for pin, net_n in comp.pins.items():
                        if net_n:
                            pin_counts.setdefault(net_n, []).append(f"{comp.ref}-{pin}")
            dangling = sorted(net for net, pins in pin_counts.items()
                              if len(pins) == 1 and not GROUND_NET.match(net))
            missing_decoupling = []
            decoupling_none = []
            unrouted_nets = []
            possible_open_nets = []
            narrow_power_traces = []
            for doc in docs:
                if doc.domain != "PCB":
                    continue
                for hint in decoupling_hints(doc):
                    if hint["risk"] == "far":
                        missing_decoupling.append(hint)
                    elif hint["risk"] == "none" and hint.get("is_supply_rail"):
                        decoupling_none.append(hint)
                conn = pcb_connectivity_hints(doc)
                unrouted_nets.extend(conn["unrouted_nets"])
                possible_open_nets.extend(conn["possible_open_nets"])
                for net_n in sorted(doc.net_names()):
                    if not SUPPLY_RAIL_NET.match(net_n):
                        continue
                    topo = net_topology(doc, net_n)
                    if topo.get("narrow_power_trace"):
                        units = doc.units if doc.units != "unknown" else "unit"
                        narrow_power_traces.append({
                            "net": net_n, f"min_width_{units}": topo.get(f"min_width_{units}"),
                            "document_uuid": doc.uuid, "board": board,
                        })
            similar_nets = similar_net_candidates(list(pin_counts.keys()), pin_counts)
            functional_risks = []
            # 1. I2C buses without a non-DNP pull-up resistor to any supply rail.
            for net_n in sorted(pin_counts):
                if not I2C_NET.search(net_n):
                    continue
                has_pullup = False
                for comp in all_board_comps:
                    if comp.dnp or not (comp.ref or "").upper().startswith("R"):
                        continue
                    comp_nets = {p.get("net") for p in comp.pads.values() if p.get("net")} | set(comp.pins.values())
                    if net_n in comp_nets and any(SUPPLY_RAIL_NET.match(n) for n in comp_nets if n != net_n):
                        has_pullup = True
                        break
                if not has_pullup and len(pin_counts.get(net_n, ())) >= 2:
                    functional_risks.append({
                        "kind": "i2c_missing_pullup", "net": net_n,
                        "pins": pin_counts[net_n][:6], "board": board,
                        "note": f"I²C 网络 {net_n} 未检出连向电源轨的非 DNP 上拉电阻（若依赖外部模块上拉请核实）。",
                    })
            # 2. Control/strap nets (EN/NRST/BOOT0) connected to only 1 component or DNP-only bias.
            for net_n, pins in sorted(pin_counts.items()):
                if not CONTROL_NET.match(net_n):
                    continue
                refs_on_net = {p.split("-", 1)[0] for p in pins}
                if len(refs_on_net) == 1:
                    functional_risks.append({
                        "kind": "control_pin_floating", "net": net_n,
                        "pins": pins[:4], "board": board,
                        "note": f"控制/启动脚网络 {net_n} 仅连接单一器件（{', '.join(sorted(refs_on_net))}），存在悬空或电平不确定的风险。",
                    })
            # 3. Critical DNP / not-in-BOM parts sitting on active power/control/bus nets.
            critical_dnp = []
            for comp in all_board_comps:
                if not (comp.dnp or not comp.in_bom) or not comp.ref:
                    continue
                comp_nets = sorted(({p.get("net") for p in comp.pads.values() if p.get("net")}
                                    | set(comp.pins.values())) - {None, ""})
                hit_nets = [n for n in comp_nets if CRITICAL_DNP_NET.search(n)]
                if hit_nets:
                    critical_dnp.append({"ref": comp.ref, "nets": hit_nets[:4],
                                         "dnp": comp.dnp, "in_bom": comp.in_bom,
                                         "document_uuid": comp.document_uuid, "board": board})
            unresolved = [{"ref": c.ref or c.id, **item}
                          for d in docs if d.domain in ("SCH", "SCH_PAGE")
                          for c in d.components.values() for item in c.unresolved_pins]
            source_files = sorted({(d.identity or {}).get("source_file")
                                   for d in docs if (d.identity or {}).get("source_file")})
            result["per_board"].append({
                "board": board, "project": (docs[0].identity or {}).get("project_name"),
                "project_uuid": (docs[0].identity or {}).get("project_uuid"),
                "source_files": source_files,
                "schematic_only": only_sch, "pcb_only": only_pcb,
                "net_mismatches": mismatches,
                "pin_side_missing": pin_side_missing[:20],
                "dnp": dnp, "not_in_bom": not_in_bom, "critical_dnp": critical_dnp[:12],
                "ambiguous_refs": ambiguous, "single_pin_nets": dangling,
                "continuity_note": ("仅检查已解析的非地网，最多列 12 项。未列出不代表导通。"
                                    "未检出走线、铺铜或连接仅为设计线索，实板开路需断电实测。"),
                "unrouted_nets": unrouted_nets[:12],
                "possible_open_nets": possible_open_nets[:12],
                "similar_nets": similar_nets,
                "functional_risks": functional_risks[:12],
                "decoupling_far": missing_decoupling,
                "decoupling_missing": decoupling_none[:12],
                "narrow_power_traces": narrow_power_traces[:12],
                "unresolved_pins": unresolved,
                "counts": {"schematic_components": len(sch), "pcb_components": len(pcb)},
            })
        result["note"] = ("原理图未命名的网络由同板 PCB 焊盘网络补全；"
                          "摘要缺失不代表对象不存在。")
        return result

    # ------------------------------------------------------------------ #
    # 4. analyze_waveform
    # ------------------------------------------------------------------ #
    def _invalidate_waveform(self, evidence_id):
        """Re-analysis revokes downstream facts tied to the previous capture view."""
        if evidence_id in self.waveform_analyses:
            digest = self.store.get(evidence_id).get("sha256")
            for item in self.store.items.values():
                if (digest and item.get("kind") == "retest"
                        and item.get("detail", {}).get("capture_sha256") == digest):
                    self.verified_evidence.discard(item["id"])
        self.verified_evidence.discard(evidence_id)
        self.waveform_analyses.pop(evidence_id, None)
        self.verified_waveform_modes.pop(evidence_id, None)
        obsolete = {key for key, fact in self.verified_facts.items()
                    if evidence_id in (fact.get("evidence_ids") or ())}
        for key in obsolete:
            self.verified_facts.pop(key)
        self.cross_check_findings[:] = [
            f for f in self.cross_check_findings
            if evidence_id not in (f.get("evidence_ids") or ())
            and not obsolete.intersection(f.get("fact_ids") or ())
        ]

    def analyze_waveform(self, evidence_id, channel=None, secondary_channel=None,
                         secondary_unit=None, window=None, task="auto"):
        if not isinstance(evidence_id, str):
            raise ToolError("波形证据编号必须是字符串。")
        try:
            meta = self._read_waveform(evidence_id, channel, secondary_channel,
                                       secondary_unit, window, task)
        except (ToolError, ValueError, KeyError, OSError, TypeError, OverflowError) as exc:
            if evidence_id in self.waveform_analyses:
                self._invalidate_waveform(evidence_id)
            if isinstance(exc, ToolError):
                raise
            raise ToolError(f"波形分析失败：{exc}") from exc
        for key, warning, action in meta.get("acquisition_flags", ()):
            if key == "factor":
                self._invalidate_waveform(evidence_id)
                raise ToolError(warning + action)
        if meta.get("missing_units") or meta != self.waveform_analyses.get(evidence_id):
            self._invalidate_waveform(evidence_id)
        if not meta.get("missing_units"):
            self.verified_evidence.add(evidence_id)
            self.verified_waveform_modes[evidence_id] = {(meta["channel"], meta["task"])}
            self.waveform_analyses[evidence_id] = meta
        return meta

    def _read_waveform(self, evidence_id, channel, secondary_channel, secondary_unit, window, task, *, _series=None):
        if task not in ("auto", "dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"):
            raise ToolError(f"不支持的波形分析模式：{task}；可选：auto / dc / ripple / uart / i2c / spi / pwm / reset / can / rs485 / usb")
        item = self.store.get(evidence_id)
        raw = item.get("raw")
        if raw is None:
            raise ToolError(f"证据 {evidence_id} 没有可读取的原始波形数据。")
        if item.get("kind") != "csv":
            raise ToolError(f"证据 {evidence_id} 不是波形 CSV。")
        table = parse_csv_table(raw)
        columns = table["headers"]
        if not columns:
            raise ToolError(f"证据 {evidence_id} 的 CSV 没有表头。")
        spec = dict(item.get("spec") or {})
        spec["file"] = item.get("name") or "capture.csv"
        spec.setdefault("time", columns[0])
        if channel is not None:
            if not isinstance(channel, str) or channel not in columns:
                raise ToolError(f"列 {channel} 不在 {evidence_id} 中；可用：{columns}")
            if channel == spec["time"]:
                raise ToolError(f"主通道不能与时间列 {channel} 相同。")
            if channel != spec.get("channel"):
                # Units, scope probes and declared test points belong to the old channel.
                for key in ("unit", "point", "probe", "resolved_probe"):
                    spec.pop(key, None)
            spec["channel"] = channel
        elif "channel" not in spec or spec["channel"] not in columns:
            if len(columns) < 2:
                raise ToolError("CSV 至少需要一列时间加一列通道。")
            spec["channel"] = columns[1]
        if secondary_channel is not None:
            if not isinstance(secondary_channel, str) or secondary_channel not in columns:
                raise ToolError(f"第二通道列 {secondary_channel} 不在 {evidence_id} 中；可用：{columns}")
            if secondary_channel == spec["time"]:
                raise ToolError(f"第二通道不能与时间列 {secondary_channel} 相同。")
            if secondary_channel == spec["channel"]:
                raise ToolError(f"第二通道不能与主通道 {secondary_channel} 相同。")
            if secondary_channel != spec.get("secondary_channel"):
                spec.pop("secondary_unit", None)
            spec["secondary_channel"] = secondary_channel
        if secondary_unit is not None:
            if not isinstance(secondary_unit, str) or not secondary_unit.strip():
                raise ToolError("secondary_unit 必须是非空单位字符串。")
            spec["secondary_unit"] = secondary_unit.strip()
        if window is not None:
            if not isinstance(window, (list, tuple)) or len(window) != 2 \
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in window):
                raise ToolError("window 必须是包含两个有限数值的 [起点, 终点]。")
            spec["window"] = [float(window[0]), float(window[1])]
        elif "window" not in spec:
            spec["window"] = _csv_span(table, spec["time"])
        unit_row = table["unit_row"]
        t_idx = columns.index(spec["time"]) if spec["time"] in columns else 0
        v_idx = columns.index(spec["channel"]) if spec["channel"] in columns else 1
        row_t = unit_row[t_idx] if unit_row and t_idx < len(unit_row) else None
        row_v = unit_row[v_idx] if unit_row and v_idx < len(unit_row) else None
        if not spec.get("time_unit"):
            spec["time_unit"] = _infer_time_unit(spec["time"]) or row_t
        if not spec.get("unit"):
            spec["unit"] = _infer_value_unit(spec["channel"]) or row_v
        if spec.get("secondary_channel") and not spec.get("secondary_unit"):
            sec_col = spec["secondary_channel"]
            sec_idx = columns.index(sec_col) if sec_col in columns else -1
            row_sec = unit_row[sec_idx] if unit_row and 0 <= sec_idx < len(unit_row) else None
            spec["secondary_unit"] = _infer_value_unit(sec_col) or row_sec
        effective_task = task
        if effective_task == "auto" and spec.get("task") in ("dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"):
            effective_task = spec["task"]
        series = {} if _series is None else _series
        meta = capture(Path("."), spec, task=effective_task, raw_bytes=raw, _parsed_table=table, _series=series)
        notes = capture_flags(meta, spec, series)
        if notes:
            meta["acquisition_flags"] = notes
        meta["evidence_id"] = evidence_id
        meta["columns"] = columns
        return meta

    # ------------------------------------------------------------------ #
    # 5. parse_firmware_config
    # ------------------------------------------------------------------ #
    def _refresh_headers(self):
        from .headers import HeaderIndex
        key = tuple((eid, item["name"], item.get("sha256")) for eid, item in self.store.items.items()
                    if item.get("kind") == "firmware" and item["name"].lower().endswith((".h", ".hpp")))
        if self._headers_key == key:
            return
        if self._headers_key is not None:
            self.firmware_analyses.clear()
            self.cross_check_findings.clear()
            self.verified_facts.clear()
        self._headers_key = key
        self._headers = HeaderIndex(self.store.items)

    def parse_firmware_config(self, evidence_id, query=None, function=None,
                              start_line=None, end_line=None):
        item = self.store.get(evidence_id)
        if item.get("kind") not in ("firmware", "text"):
            raise ToolError(f"证据 {evidence_id}（类型 {item.get('kind')}）不是固件或文本源码文件。")
        raw = item.get("raw")
        if raw is None:
            raise ToolError(f"证据 {evidence_id} 没有可读取的固件文本。")
        self._refresh_headers()
        try:
            result = parse_firmware(
                evidence_id, item["name"], raw,
                sha256=item.get("sha256"), ir=self.ir,
                headers=self._headers.for_file(item["name"], raw),
            )
        except (ValueError, OverflowError, UnicodeError, IndexError) as exc:
            raise ToolError(f"固件 {evidence_id} 解析失败：{exc}") from exc
        self.firmware_analyses[evidence_id] = result
        if any(v is not None for v in (query, function, start_line, end_line)):
            result = dict(result)
            result["snippet"] = read_firmware_snippet(
                evidence_id, item["name"], raw,
                query=query, function=function,
                start_line=start_line, end_line=end_line,
            )
        return result

    # ------------------------------------------------------------------ #
    # 6. inspect_image_roi
    # ------------------------------------------------------------------ #
    def inspect_image_roi(self, evidence_id, x1, y1, x2, y2, reason):
        item = self.store.get(evidence_id)
        raw = item.get("raw")
        if raw is None or item.get("kind") != "image":
            raise ToolError(f"证据 {evidence_id} 不是可裁剪的图片。")
        try:
            from PIL import Image, ImageOps
        except ImportError as exc:  # pragma: no cover - dependency documented
            raise ToolError("缺少 Pillow，无法裁剪图像。") from exc
        for value in (x1, y1, x2, y2):
            if not isinstance(value, (int, float)) or not 0 <= value <= 1:
                raise ToolError("ROI 坐标必须是 0..1 的归一化数值。")
        if x2 <= x1 or y2 <= y1:
            raise ToolError("ROI 需要 x2 > x1 且 y2 > y1。")
        with Image.open(io.BytesIO(raw)) as image:
            image = ImageOps.exif_transpose(image)
            width, height = image.size
            box = (int(x1 * width), int(y1 * height), int(x2 * width), int(y2 * height))
            crop = image.crop(box)
            longest = max(crop.size)
            if longest < 1200:
                scale = 1200 / max(longest, 1)
                crop = crop.resize((max(1, int(crop.width * scale)),
                                    max(1, int(crop.height * scale))), Image.LANCZOS)
            buffer = io.BytesIO()
            crop.convert("RGB").save(buffer, "JPEG", quality=92)
        data = buffer.getvalue()
        digest = hashlib.sha256(data).hexdigest()
        index = sum(1 for key in self.store.items if key.startswith(f"{evidence_id}-ROI-")) + 1
        new_id = f"{evidence_id}-ROI-{index}"
        record = {"id": new_id, "name": f"{item['name']} · ROI {index}",
                  "kind": "image", "sha256": digest,
                  "raw": data, "detail": {"source": evidence_id,
                                          "pixel_box": list(box),
                                          "normalized_box": [x1, y1, x2, y2],
                                          "reason": str(reason)[:400],
                                          "size": list(crop.size)}}
        self.store.add(record)
        if self.workspace:
            # Content-address ROI files by hash so a later round cropping the
            # same image never overwrites an earlier round's archived crop.
            roi_dir = self.workspace / "rois"
            roi_dir.mkdir(parents=True, exist_ok=True)
            target = roi_dir / f"{new_id}-{digest[:12]}.jpg"
            target.write_bytes(data)
            record["path"] = str(target)
        return {"evidence_id": new_id, "source": evidence_id, "reason": reason,
                "pixel_box": list(box), "size": list(crop.size),
                "note": "已注册为新证据子项，下一轮视觉推理可直接引用。"}

    # ------------------------------------------------------------------ #
    # 7. lookup_fault_knowledge
    # ------------------------------------------------------------------ #
    def lookup_fault_knowledge(self, symptom="", query="", board_class="",
                               domain="", component_or_net="",
                               include_niche=True, limit=5):
        try:
            return _lookup_fault_knowledge(
                symptom=symptom, query=query, board_class=board_class,
                domain=domain, component_or_net=component_or_net,
                include_niche=include_niche, limit=limit,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    # ------------------------------------------------------------------ #
    # 8. analyze_runtime
    # ------------------------------------------------------------------ #
    def analyze_runtime(self, evidence_ids=None, evidence_id=None,
                        task="auto", peripheral=None):
        if task not in ("auto", "boot", "errors", "clocks", "i2c", "uart", "fault", "reset"):
            raise ToolError(f"不支持的运行日志分析模式：{task}")
        # Parse uploaded maps and ELF/AXF debug images once so crash PC/LR/backtrace can resolve symbols.
        for mid, mitem in self.store.items.items():
            if mitem.get("kind") == "symbol_map" and mid not in self.symbol_maps:
                mraw = mitem.get("raw")
                if mraw is not None:
                    self.symbol_maps[mid] = parse_symbol_map(
                        mid, mitem["name"], mraw, sha256=mitem.get("sha256"),
                    )

        targets: list[str] = []
        if evidence_id is not None:
            if not isinstance(evidence_id, str) or not evidence_id.strip():
                raise ToolError("evidence_id 必须是非空字符串。")
            targets.append(evidence_id.strip())
        if evidence_ids is not None:
            if not isinstance(evidence_ids, list) or not all(isinstance(x, str) and x.strip() for x in evidence_ids):
                raise ToolError("evidence_ids 必须是非空字符串数组。")
            for x in evidence_ids:
                if x.strip() not in targets:
                    targets.append(x.strip())
        if not targets:
            targets = [
                eid for eid, item in self.store.items.items()
                if item.get("kind") in ("runtime_log", "runtime_trace", "crash_dump", "register_snapshot")
            ]
        if not targets:
            raise ToolError("本轮没有可分析的运行日志、崩溃转储、寄存器快照或 JSONL 事件流证据。")
        results = []
        for eid in targets[:8]:
            item = self.store.get(eid)
            raw = item.get("raw")
            if raw is None:
                raise ToolError(f"证据 {eid} 没有可读取的日志文本内容。")
            if item.get("kind") not in ("runtime_log", "runtime_trace", "crash_dump", "register_snapshot", "text"):
                raise ToolError(f"证据 {eid}（类型 {item.get('kind')}）不是运行日志、崩溃转储或文本文件。")
            res = analyze_runtime_evidence(
                eid, item["name"], raw,
                sha256=item.get("sha256"), task=task, peripheral=peripheral,
                symbol_maps=self.symbol_maps or None,
            )
            self.runtime_analyses[eid] = res
            self._runtime_cache_sig[eid] = (peripheral, tuple(sorted(self.symbol_maps)))
            results.append(res)
        if evidence_id is not None and evidence_ids is None and len(results) == 1:
            return results[0]
        return {
            "count": len(results),
            "results": results,
            "symbol_maps_loaded": sorted(self.symbol_maps),
            "total_boots": sum(r.get("boot_count", 0) for r in results),
            "total_errors": sum(len(r.get("errors") or ()) for r in results),
            "note": "运行日志、崩溃转储与符号反查仅表示程序已记录的执行事实，不能单独替代实测确认根因。",
        }

    # ------------------------------------------------------------------ #
    # 9. cross_check_interface
    # ------------------------------------------------------------------ #
    def cross_check_interface(self, peripheral="auto", firmware_ids=None,
                              runtime_ids=None, waveform_ids=None,
                              board=None, device_ref=None):
        def _select_ids(explicit, allowed_kinds):
            if explicit is not None:
                if not isinstance(explicit, list) or not all(isinstance(x, str) for x in explicit):
                    raise ToolError("证据编号列表必须是字符串数组。")
                for eid in explicit:
                    it = self.store.get(eid)
                    if it.get("kind") not in allowed_kinds:
                        raise ToolError(
                            f"证据 {eid}（类型 {it.get('kind')}）不匹配所需证据类别 {sorted(allowed_kinds)}。"
                        )
                return list(dict.fromkeys(explicit))
            return [eid for eid, it in self.store.items.items() if it.get("kind") in allowed_kinds]

        fw_ids = _select_ids(firmware_ids, ("firmware",))
        rt_ids = _select_ids(runtime_ids, ("runtime_log", "runtime_trace", "crash_dump", "register_snapshot", "text"))
        wf_ids = _select_ids(waveform_ids, ("csv",))

        self._refresh_headers()
        fw_map = {}
        for fid in fw_ids:
            if fid not in self.firmware_analyses:
                self.parse_firmware_config(fid)
            fw_map[fid] = self.firmware_analyses[fid]

        # Re-run runtime analysis if symbol_maps changed or cached under a narrowed peripheral filter
        current_map_sig = tuple(sorted(
            mid for mid, mit in self.store.items.items() if mit.get("kind") == "symbol_map"
        ))
        rt_map = {}
        for rid in rt_ids:
            item_r = self.store.get(rid)
            if item_r.get("kind") == "text" and runtime_ids is None:
                # Auto-selection only pulls structured runtime files (explicit or offline-tagged logs handled via runtime_ids)
                if rid not in self.runtime_analyses:
                    continue
            if rid not in self.runtime_analyses or self._runtime_cache_sig.get(rid) != (None, current_map_sig):
                self.analyze_runtime(evidence_id=rid)
            rt_map[rid] = self.runtime_analyses[rid]

        wf_map = {}
        for wid in wf_ids:
            if wid not in self.waveform_analyses:
                item = self.store.get(wid)
                spec = item.get("spec") or {}
                try:
                    self.analyze_waveform(
                        wid,
                        channel=spec.get("channel"),
                        secondary_channel=spec.get("secondary_channel"),
                        secondary_unit=spec.get("secondary_unit"),
                        task=spec.get("task") or "auto",
                    )
                except ToolError:
                    continue
            if wid in self.waveform_analyses:
                wf_map[wid] = self.waveform_analyses[wid]

        outcome = _run_cross_check(
            peripheral,
            firmware_analyses=fw_map,
            runtime_analyses=rt_map,
            waveform_analyses=wf_map,
            store_items={key: item for key, item in self.store.items.items()
                         if item.get("kind") != "retest" or key in self.verified_evidence},
            ir=self.ir,
            board=board,
            device_ref=device_ref,
            fact_counter=self._fact_counter,
        )
        for fact in outcome.get("verified_facts") or ():
            self.verified_facts[fact["fact_id"]] = fact
        for finding in outcome.get("findings") or ():
            if finding not in self.cross_check_findings:
                self.cross_check_findings.append(finding)
        return outcome

    # ------------------------------------------------------------------ #
    def call(self, name, arguments):
        if not isinstance(name, str) or name not in TOOL_NAMES:
            raise ToolError(f"未知工具 {name}；可用：{sorted(TOOL_NAMES)}")
        handler = getattr(self, name)
        if not isinstance(arguments, dict):
            raise ToolError("工具参数必须是 JSON 对象。")
        try:
            return handler(**arguments)
        except TypeError as exc:
            raise ToolError(f"工具 {name} 参数不匹配：{exc}") from exc


TOOL_NAMES = {
    "query_components", "trace_net_topology", "check_design_consistency",
    "analyze_waveform", "parse_firmware_config", "inspect_image_roi",
    "lookup_fault_knowledge", "analyze_runtime", "cross_check_interface",
}

TOOL_SCHEMAS = [
    {"name": "query_components",
     "description": "按关键词、位号或网络查询器件详情、封装、BOM/DNP 状态、引脚网络与 PCB 焊盘坐标。只读。",
     "parameters": {"type": "object", "properties": {
         "query": {"type": "string", "description": "关键词，例如 100nF、TPS54331"},
         "designator": {"type": "string", "description": "精确位号，例如 R7"},
         "net": {"type": "string", "description": "网络名，例如 EN"},
         "dnp_only": {"type": "boolean", "description": "只列出标记 DNP 的器件"}},
         "required": []}},
    {"name": "trace_net_topology",
     "description": "返回某网络的原理图引脚连接（含 unresolved）、PCB 焊盘、走线（线宽/层/圆弧）、过孔与最近地孔、去耦电容距离及几何风险线索。多板工程可指定 board。只读。",
     "parameters": {"type": "object", "properties": {
         "net_name": {"type": "string"},
         "board": {"type": "string", "description": "可选：多板工程中限定目标板名"}}, "required": ["net_name"]}},
    {"name": "check_design_consistency",
     "description": "比对原理图与 PCB 的器件与网络差异，列出 DNP/不入 BOM（含关键路径 DNP）、单引脚悬空网络、PCB 未布通/疑似开路网络、近似网名拼写疑点、I2C 缺上拉/控制脚悬空、电源线宽过细及去耦缺失/过远。只读。",
     "parameters": {"type": "object", "properties": {}, "required": []}},
    {"name": "analyze_waveform",
     "description": "对已上传的波形 CSV 做确定性计算（直流/纹波/UART 波特率/I²C 上升时间与帧解码/SPI CPOL与CS提前拉高/PWM 频率占空比/NRST 周期复位与电源跌落/CAN 差分与速率/RS485 DE 提前拉低/USB D+D- 上拉与极性），自动兼容主流仪器导出格式。缺少单位声明时返回 missing_units。只读。",
     "parameters": {"type": "object", "properties": {
         "evidence_id": {"type": "string"},
         "channel": {"type": "string"},
         "secondary_channel": {"type": "string", "description": "可选：双通道模式（I²C/SPI/复位+电源轨/CAN/RS485/USB）下的第二通道列名"},
         "secondary_unit": {"type": "string", "enum": ["V", "mV", "uV", "logic"], "description": "可选：显式声明第二通道的电压或逻辑单位"},
         "window": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
         "task": {"type": "string", "enum": ["auto", "dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"]}},
         "required": ["evidence_id"]}},
    {"name": "parse_firmware_config",
     "description": "解析 .ioc/.c/.h/.cpp/.hpp/.ino/.ld/.dts/.dtsi/.conf/.ini 固件与链接脚本配置，支持 STM32 HAL / ESP-IDF / Arduino / Zephyr，提取 GPIO、UART、I²C、SPI、CAN、RS485、USB、RCC、NVIC/ISR、DMA、看门狗、RTOS 任务与栈、Bootloader VTOR 与 Flash/EEPROM 写时序及行号定位，并支持受控只读源码切片。只读。",
     "parameters": {"type": "object", "properties": {
         "evidence_id": {"type": "string"},
         "query": {"type": "string", "description": "可选：按关键词查看带行号的只读源码上下文"},
         "function": {"type": "string", "description": "可选：按 C 函数名查看受控源码切片"},
         "start_line": {"type": "integer", "description": "可选：切片起始行号（1-based）"},
         "end_line": {"type": "integer", "description": "可选：切片结束行号（1-based）"}},
         "required": ["evidence_id"]}},
    {"name": "inspect_image_roi",
     "description": "按归一化坐标从原始高清板照或波形截图裁剪局部高分辨率图像，注册为新证据子项供下一轮视觉推理使用。",
     "parameters": {"type": "object", "properties": {
         "evidence_id": {"type": "string"},
         "x1": {"type": "number"}, "y1": {"type": "number"},
         "x2": {"type": "number"}, "y2": {"type": "number"},
         "reason": {"type": "string"}},
         "required": ["evidence_id", "x1", "y1", "x2", "y2", "reason"]}},
    {"name": "lookup_fault_knowledge",
     "description": "检索本地结构化 PCB/PCBA 与软硬接口故障知识库（含设计/焊接/器件物理/固件配置/驱动协议与测试伪故障），返回机理、区分实验、反证与实验室升级边界。只读，不产生实测确认依据。",
     "parameters": {"type": "object", "properties": {
         "symptom": {"type": "string", "description": "故障现象描述，例如 断电微亮 残留电压 或 I2C 地址 NACK"},
         "query": {"type": "string", "description": "补充关键词或故障ID"},
         "board_class": {"type": "string", "description": "可选：A_shoddy / B_broken / C_silent"},
         "domain": {"type": "string", "description": "可选：schematic / pcb_layout / assembly / fab_reliability / device_physics / firmware_interface / measurement_artifact"},
         "component_or_net": {"type": "string", "description": "可选：关联器件或总线，如 MLCC、LDO、BGA、I2C、USART1"},
         "include_niche": {"type": "boolean", "description": "是否包含小众疑难杂症，默认 true"},
         "limit": {"type": "integer", "description": "返回条目数（1..10），默认 5"}},
         "required": []}},
    {"name": "analyze_runtime",
     "description": "只读解析串口日志（.log/.txt）、JSONL 事件流（.jsonl）、崩溃转储（.crash/.dump）与寄存器快照（.snapshot.json），自动读取本轮 .elf/.axf 的函数、源码行号与构建编号，脱敏凭据，解码 Cortex-M HardFault（CFSR/HFSR/MMFAR/BFAR/PC/LR）与 ESP32 Panic，并结合已上传 .map 符号表反查函数区间（不伪造源码行号）。只读，不单独授予 confirmed 资格。",
     "parameters": {"type": "object", "properties": {
         "evidence_id": {"type": "string", "description": "单份日志/崩溃证据编号"},
         "evidence_ids": {"type": "array", "items": {"type": "string"}, "description": "批量日志/崩溃证据编号列表"},
         "task": {"type": "string", "enum": ["auto", "boot", "errors", "clocks", "i2c", "uart", "fault", "reset"]},
         "peripheral": {"type": "string", "description": "可选：按目标外设过滤，如 I2C1 / USART1 / SPI1"}},
         "required": []}},
    {"name": "cross_check_interface",
     "description": "将固件配置、链接脚本、运行日志/崩溃转储/.map 符号、板级拓扑与实测波形按外设实例先绑定再交叉核对（覆盖 I²C 地址移位与推挽、时钟树缩放、看门狗 vs 欠压、HardFault/Panic、SPI CPOL/CS、NVIC/ISR、DMA、RTOS 栈溢出/中断优先级/死锁、状态机卡滞、Bootloader VTOR 偏移、Flash/EEPROM 写时序、CAN/RS485/USB 软硬联合），产出后端 verified_facts。只读。",
     "parameters": {"type": "object", "properties": {
         "peripheral": {"type": "string", "description": "目标外设或域，如 I2C1 / USART1 / SPI1 / CAN1 / RS485 / USB / RCC / RESET / FAULT / NVIC / DMA / RTOS / BOOTLOADER / FLASH / STATE_MACHINE / auto"},
         "firmware_ids": {"type": "array", "items": {"type": "string"}, "description": "可选：限定参与比对的固件证据编号"},
         "runtime_ids": {"type": "array", "items": {"type": "string"}, "description": "可选：限定参与比对的运行日志/崩溃证据编号"},
         "waveform_ids": {"type": "array", "items": {"type": "string"}, "description": "可选：限定参与比对的波形 CSV 证据编号"},
         "board": {"type": "string", "description": "可选：限定目标板名"},
         "device_ref": {"type": "string", "description": "可选：限定目标芯片位号"}},
         "required": []}},
]


# --------------------------------------------------------------------------- #
def _csv_columns(raw: bytes):
    return parse_csv_table(raw)["headers"]


def _csv_span(table, time_column):
    headers = table["headers"]
    if time_column not in headers:
        return [0.0, 0.0]
    t_idx = headers.index(time_column)
    first = last = None
    for row in table["rows"]:
        if t_idx >= len(row):
            continue
        try:
            value = float(row[t_idx])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(value):
            continue
        if first is None:
            first = value
        last = value
    return [first or 0.0, last if last is not None else 0.0]


_infer_time_unit = infer_time_unit
_infer_value_unit = infer_value_unit


def _function_tokens(text):
    upper = (text or "").upper()
    return {token for token in FUNCTION_TOKENS if token in upper}
