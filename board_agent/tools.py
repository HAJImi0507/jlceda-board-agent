"""Seven strictly read-only, deterministic hardware analysis tools.

The same toolbox is used by the CLI, the web desk and the agent tool loop, so a
number produced in one surface is by construction identical in the others.

No tool can execute shell commands, write to the project, or reach the network.
The single exception to "read-only" is :meth:`ToolBox.inspect_image_roi`, which
registers a new *evidence* sub-item inside the current session folder — it never
mutates any user file.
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
from .evidence import capture, parse_csv_table
from .knowledge import lookup_fault_knowledge as _lookup_fault_knowledge

READ_ONLY_NOTE = "所有工具只读：不得执行命令、写入工程文件或访问网络。"

FIRMWARE_SUFFIXES = {".ioc", ".c", ".h", ".txt"}
PIN_TOKEN = re.compile(r"\b(P[A-G]\d{1,2}|GPIO_NUM_\d{1,2})\b")
FUNCTION_TOKENS = ("TX", "RX", "SCL", "SDA", "SCK", "MOSI", "MISO", "NSS", "PWM",
                   "TIM", "ADC", "DAC", "EXTI", "WKUP", "MCO", "NRST", "BOOT",
                   "SWDIO", "SWCLK", "CAN", "USB")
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
            out.append(card)
        return out


class ToolBox:
    def __init__(self, ir=None, store=None, workspace=None):
        self.ir = ir
        self.store = store or EvidenceStore()
        self.workspace = Path(workspace) if workspace else None
        self.verified_evidence: set[str] = {
            item["id"] for item in self.store.items.values()
            if item.get("kind") in ("measured", "retest") and item.get("verified") is True
        }
        self.verified_waveform_modes: dict[str, set[tuple[str, str]]] = {}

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
    def analyze_waveform(self, evidence_id, channel=None, secondary_channel=None,
                         window=None, task="auto"):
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
        spec["file"] = item.get("path") or item["name"]
        spec.setdefault("time", columns[0])
        if channel:
            if channel not in columns:
                raise ToolError(f"列 {channel} 不在 {evidence_id} 中；可用：{columns}")
            spec["channel"] = channel
        elif "channel" not in spec or spec["channel"] not in columns:
            if len(columns) < 2:
                raise ToolError("CSV 至少需要一列时间加一列通道。")
            spec["channel"] = columns[1]
        if secondary_channel:
            if secondary_channel not in columns:
                raise ToolError(f"第二通道列 {secondary_channel} 不在 {evidence_id} 中；可用：{columns}")
            spec["secondary_channel"] = secondary_channel
        if window:
            if len(window) != 2:
                raise ToolError("window 必须是 [起点, 终点]。")
            spec["window"] = list(window)
        elif "window" not in spec:
            spec["window"] = _csv_span(raw, spec["time"])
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
        if effective_task == "auto" and spec.get("task") in ("dc", "ripple", "uart", "i2c"):
            effective_task = spec["task"]
        source = Path(spec["file"])
        if not source.exists():
            if self.workspace is None:
                raise ToolError("波形文件路径不可用。")
            source = Path(self.workspace) / "blobs" / f"{item.get('sha256') or item['id']}.csv"
            source.parent.mkdir(parents=True, exist_ok=True)
            source.write_bytes(raw)
        # capture() resolves the file relative to the folder it is given.
        spec["file"] = source.name
        try:
            meta = capture(source.parent, spec, task=effective_task)
        except (KeyError, ValueError, OSError) as exc:
            # A forced failure on this file must not let a prior unrelated mode
            # masquerade as verified evidence for the failed request.
            if task != "auto" or channel is not None:
                self.verified_evidence.discard(evidence_id)
            raise ToolError(f"波形分析失败：{exc}") from exc
        if meta.get("missing_units"):
            self.verified_evidence.discard(evidence_id)
        else:
            self.verified_evidence.add(evidence_id)
            self.verified_waveform_modes.setdefault(evidence_id, set()).add(
                (spec["channel"], meta.get("task", effective_task)))
        meta["evidence_id"] = evidence_id
        meta["columns"] = columns
        return meta

    # ------------------------------------------------------------------ #
    # 5. parse_firmware_config
    # ------------------------------------------------------------------ #
    def parse_firmware_config(self, evidence_id):
        item = self.store.get(evidence_id)
        raw = item.get("raw")
        if raw is None:
            raise ToolError(f"证据 {evidence_id} 没有可读取的固件文本。")
        text = _decode_text(raw)
        # Comments routinely contain example baud rates and pin names that are
        # not what the build actually uses; strip them before extracting.
        code = _strip_comments(text)
        pins, baud, macros, clocks = {}, [], {}, {}
        if item["name"].lower().endswith(".ioc"):
            for line in text.splitlines():
                if "=" not in line or line.lstrip().startswith("#"):
                    continue
                key, _, value = line.partition("=")
                key, value = key.strip(), value.strip()
                macros[key] = value
                if "BaudRate" in key:
                    try:
                        baud.append({"key": key, "baud": int(value)})
                    except ValueError:
                        pass
                if key.startswith("RCC.") and any(t in key for t in ("HSE", "HSI", "LSE", "SYSCLK", "APB", "PLL")):
                    clocks[key] = value
                match = re.match(r"^(P[A-G]\d{1,2})\.(Mode|Signal|GPIO_Label)$", key)
                if match:
                    pins.setdefault(match.group(1), {})[match.group(2)] = value
        else:
            for match in re.finditer(r"#define\s+(\w*(?:Baud|BAUD)\w*)\s+(\d+)", code):
                macros[match.group(1)] = match.group(2)
                baud.append({"key": match.group(1), "baud": int(match.group(2))})
            for match in re.finditer(r"(\w*(?:BaudRate|Baud)\w*)\s*=\s*(\d+)", code):
                macros[match.group(1)] = match.group(2)
                baud.append({"key": match.group(1), "baud": int(match.group(2))})
            # Bind the port from the HAL_GPIO_Init call that actually consumes
            # this pin assignment, never from a blind character window.
            for match in re.finditer(
                    r"GPIO_InitStruct\.Pin\s*=\s*((?:GPIO_PIN_\d+\s*\|\s*)*GPIO_PIN_\d+)",
                    code):
                tail = code[match.end():match.end() + 600]
                port = re.search(r"HAL_GPIO_Init\s*\(\s*GPIO([A-G])", tail)
                if not port:
                    continue
                for number in re.findall(r"GPIO_PIN_(\d{1,2})", match.group(1)):
                    pins.setdefault(f"P{port.group(1)}{number}", {})["Mode"] = "GPIO"
            for match in PIN_TOKEN.finditer(code):
                pins.setdefault(match.group(1), {})

        conflicts = []
        records = {}
        if self.ir is not None:
            for pin, config in sorted(pins.items()):
                pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(pin) + r"(?![0-9])",
                                     re.I)
                nets = sorted({n for c in self.ir.components() for n in
                               list(c.pins.values()) + [p.get("net") for p in c.pads.values()]
                               if n and pattern.search(n)})
                signal = config.get("Signal") or config.get("Mode") or ""
                declared = _function_tokens(signal)
                actual = _function_tokens(" ".join(nets))
                record = {"pin": pin, "firmware": config, "board_nets": nets}
                if declared and actual and not (declared & actual):
                    record["conflict"] = True
                    conflicts.append(record)
                elif nets:
                    record["conflict"] = False
                records[pin] = record
        else:
            records = {pin: {"pin": pin, "firmware": config, "board_nets": []}
                       for pin, config in sorted(pins.items())}
        return {"evidence_id": evidence_id, "file": item["name"],
                "sha256": item.get("sha256"), "pins": records, "baud": baud,
                "clocks": clocks,
                "macros": dict(list(macros.items())[:60]),
                "conflicts": conflicts,
                "note": "固件文本只作为证据；已剔除注释；未出现的引脚或外设不得当作不存在。"}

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
    def call(self, name, arguments):
        handler = getattr(self, name, None)
        if handler is None or name.startswith("_") or name not in TOOL_NAMES:
            raise ToolError(f"未知工具 {name}；可用：{sorted(TOOL_NAMES)}")
        if not isinstance(arguments, dict):
            raise ToolError("工具参数必须是 JSON 对象。")
        try:
            return handler(**arguments)
        except TypeError as exc:
            raise ToolError(f"工具 {name} 参数不匹配：{exc}") from exc


TOOL_NAMES = {"query_components", "trace_net_topology", "check_design_consistency",
              "analyze_waveform", "parse_firmware_config", "inspect_image_roi",
              "lookup_fault_knowledge"}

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
     "description": "对已上传的波形 CSV 做确定性计算（直流/纹波/UART 波特率/I²C 30%–70% 上升时间、死锁检测与双通道帧解码），自动兼容 Rigol/Siglent/Tektronix/Keysight/Saleae/PulseView 原生导出格式。缺少单位声明时返回 missing_units，不会输出无单位数值。只读。",
     "parameters": {"type": "object", "properties": {
         "evidence_id": {"type": "string"},
         "channel": {"type": "string"},
         "secondary_channel": {"type": "string", "description": "可选：I²C 双通道模式下的第二通道列名（如 SDA 或 SCL）"},
         "window": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
         "task": {"type": "string", "enum": ["auto", "dc", "ripple", "uart", "i2c"]}},
         "required": ["evidence_id"]}},
    {"name": "parse_firmware_config",
     "description": "解析 .ioc/.c/.h/.txt 固件配置，提取 GPIO 引脚复用与波特率，并与已加载工程的网络名交叉比对冲突。只读。",
     "parameters": {"type": "object", "properties": {
         "evidence_id": {"type": "string"}}, "required": ["evidence_id"]}},
    {"name": "inspect_image_roi",
     "description": "按归一化坐标从原始高清板照或波形截图裁剪局部高分辨率图像，注册为新证据子项供下一轮视觉推理使用。",
     "parameters": {"type": "object", "properties": {
         "evidence_id": {"type": "string"},
         "x1": {"type": "number"}, "y1": {"type": "number"},
         "x2": {"type": "number"}, "y2": {"type": "number"},
         "reason": {"type": "string"}},
         "required": ["evidence_id", "x1", "y1", "x2", "y2", "reason"]}},
    {"name": "lookup_fault_knowledge",
     "description": "检索本地结构化 PCB/PCBA 故障知识库（覆盖常见设计/焊接/软硬故障与小众疑难杂症：如寄生供电倒灌、MLCC偏压与啸叫、LDO ESR振荡、I2C锁死、晶振负阻、WLCSP光敏、BGA枕头效应、沉金黑盘、CAF、锡须、助焊剂漏电与探头伪故障），返回机理、区分实验、反证与实验室升级边界。只读，不产生实测确认依据。",
     "parameters": {"type": "object", "properties": {
         "symptom": {"type": "string", "description": "故障现象描述，例如 断电微亮 残留电压 或 常温正常受热死机"},
         "query": {"type": "string", "description": "补充关键词或故障ID"},
         "board_class": {"type": "string", "description": "可选：A_shoddy / B_broken / C_silent"},
         "domain": {"type": "string", "description": "可选：schematic / pcb_layout / assembly / fab_reliability / device_physics / firmware_interface / measurement_artifact"},
         "component_or_net": {"type": "string", "description": "可选：关联器件或总线，如 MLCC、LDO、BGA、I2C、USB-C"},
         "include_niche": {"type": "boolean", "description": "是否包含小众疑难杂症，默认 true"},
         "limit": {"type": "integer", "description": "返回条目数（1..10），默认 5"}},
         "required": []}},
]


# --------------------------------------------------------------------------- #
def _decode_text(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _strip_comments(text: str) -> str:
    """Remove ``/* … */`` and ``// …`` comments while keeping line structure."""
    without_block = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    return re.sub(r"//[^\n]*", "", without_block)


def _csv_columns(raw: bytes):
    return parse_csv_table(raw)["headers"]


def _csv_span(raw: bytes, time_column):
    table = parse_csv_table(raw)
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


def _infer_time_unit(column):
    token = str(column or "").strip().lower()
    for suffix, canonical in (
        ("milliseconds", "ms"), ("millisecond", "ms"), ("msec", "ms"),
        ("microseconds", "us"), ("microsecond", "us"), ("usec", "us"),
        ("nanoseconds", "ns"), ("nanosecond", "ns"), ("nsec", "ns"),
        ("seconds", "s"), ("second", "s"), ("sec", "s"),
        ("ns", "ns"), ("us", "us"), ("µs", "us"), ("ms", "ms"), ("s", "s"),
    ):
        if token.endswith("_" + suffix) or token.endswith("(" + suffix + ")") \
                or token.endswith("[" + suffix + "]"):
            return canonical
    return None


def _infer_value_unit(column):
    token = str(column or "").strip().lower()
    for suffix, canonical in (
        ("millivolts", "mV"), ("millivolt", "mV"),
        ("microvolts", "uV"), ("microvolt", "uV"),
        ("mv", "mV"), ("uv", "uV"), ("µv", "uV"),
        ("volts", "V"), ("volt", "V"), ("v", "V"),
    ):
        if token.endswith("_" + suffix) or token.endswith("(" + suffix + ")") \
                or token.endswith("[" + suffix + "]"):
            return canonical
    if token in ("tx", "rx", "logic", "d0", "d1", "d2", "d3", "d4", "d5", "d6", "d7"):
        return "logic"
    return None


def _function_tokens(text):
    upper = (text or "").upper()
    return {token for token in FUNCTION_TOKENS if token in upper}
