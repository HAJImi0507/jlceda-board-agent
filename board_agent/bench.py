"""Evidence-based bench comparisons shared by the offline report and upload desk."""
from __future__ import annotations

import math
import re


def supply_check(waves, store, ir):
    """Compare synchronous VIN/VOUT. Never pair inputs/outputs from unrelated traces."""
    pairs = [(eid, r["supply_channels"]) for eid, r in waves.items()
             if {"VIN", "VOUT"} <= (r.get("supply_channels") or {}).keys()]
    if len(pairs) != 1:
        return None
    eid, rails = pairs[0]
    vin, out = rails["VIN"], rails["VOUT"]
    if vin["min_V"] < 1 or max(abs(out["min_V"]), abs(out["max_V"])) > .2:
        return None
    en_id, en = eid, rails.get("EN")
    if en is None:
        candidates = [(key, w["supply_channels"]["EN"]) for key, w in waves.items()
                      if set(w.get("supply_channels") or ()) == {"EN"}]
        if len(candidates) == 1 and (not ir or len(ir.groups()) == 1):
            en_id, en = candidates[0]
    manual_en = None
    if en is None and (not ir or len(ir.groups()) == 1):
        manual = [item for item in store.items.values()
                  if item.get("kind") in ("measured", "retest") and item.get("verified")
                  and item["detail"].get("metric") == "voltage"
                  and item["detail"].get("value_V") is not None
                  and re.fullmatch(r"(?:EN|ENABLE)(?:\s*(?:对地|[-/]\s*GND))?",
                                   item["detail"]["point"], re.I)]
        if len(manual) == 1:
            manual_en = manual[0]
            en_id = manual_en["id"]
            value = manual_en["detail"]["value_V"]
            en = {"min_V": value, "max_V": value, "mean_V": value}
    evidence = [eid]
    observation = (f"{eid} 同窗均值 VIN {vin['mean_V']:.3f} V，VOUT {out['mean_V']:.3f} V。"
                   "输入有电压，输出接近零。")
    location = {"label": "VIN → EN → VOUT · 输出接近零"}
    # A net name can be highlighted only on a unique board and document.
    if ir and len(ir.groups()) == 1:
        targets = [doc for doc in ir.documents if doc.domain == "PCB" and "EN" in doc.net_names()]
        if len(targets) == 1:
            doc = targets[0]
            location.update(net="EN", document_uuid=doc.uuid)
            source = (doc.identity or {}).get("source_file")
            evidence.extend(i["id"] for i in store.items.values()
                            if i.get("kind") == "design" and i["name"] == source)
    if en is not None:
        if en_id != eid:
            evidence.append(en_id)
        note = "同窗" if en_id == eid else "另一次采集，需核对工况"
        if manual_en:
            observation += f"{en_id} 补测 EN 为 {en['mean_V']:.3f} V，需核对两次工况是否相同。"
        else:
            observation += f"{en_id} 的 EN 均值为 {en['mean_V']:.3f} V（{note}）。"
    if en is None:
        check_id = "measure_en"
        instruction = "核对芯片手册和使能极性，补测 EN 对参考地电压，并记录同一工况的 VIN、VOUT。"
        yes = "若 EN 未进入有效区间，先查使能控制、分压及欠压锁定。"
        no = "若 EN 有效且 VIN 满足启动条件，再核查输出保护、负载和后级通路。"
    elif max(abs(en["min_V"]), abs(en["max_V"])) <= .2:
        check_id = "compare_en"
        location["label"] = "EN 与输出均接近零 · 核对使能支路"
        instruction = "先查 EN 有效极性和启动门限，核对使能控制、偏置和分压网络，再同步采集 EN、VIN 与 VOUT。"
        yes = "若高有效 EN 恢复后输出随之恢复，支持使能支路阻断。"
        no = "若 EN 已有效但仍无输出，核查输入启动条件、过流保护及输出通路。"
    else:
        check_id = "compare_output"
        instruction = "对照手册核验 VIN 与 EN 的启动条件，分开测稳压器输出端和负载端。"
        yes = "稳压器端正常但端口近零，优先检查串联保护和连接器。"
        no = "两端均无输出，回查启动时序、保护状态与负载。"
    hyp = {
        "category": "其他", "status": "hypothesis", "confidence": "medium",
        "location": location, "observation": observation, "evidence": evidence,
        "counter_evidence": "尚未核实器件启动门限、使能极性、负载与采样时刻，不能由电平直接判定器件损坏。",
        "repair": instruction,
        "revision": "为输入、使能、稳压器输出和负载端分别保留测试点，并标明参考地。",
        "verify": "固定输入和负载，仅改变已核实的控制因素，记录启动过程和稳态输出是否满足设计要求。",
    }
    return hyp, {"id": check_id, "instruction": instruction, "evidence": evidence,
                 "expected_if_true": yes, "expected_if_false": no}


_SETUP_FIELDS = {"load_mA": "负载", "input_V": "输入", "probe": "探头与接地",
                 "bandwidth_MHz": "带宽", "coupling": "耦合", "sample_rate_Hz": "采样率"}


def ripple_comparison(first, second, store):
    """Return missing/different conditions, checking declared rates against the CSV."""
    setups = [(store.get(key).get("spec") or {}).get("setup") or {} for key, _ in (first, second)]
    issues = []
    for key, label in _SETUP_FIELDS.items():
        a, b = (s.get(key) for s in setups)
        if a in (None, "") or b in (None, ""):
            issues.append(label + "未填")
        elif a != b:
            issues.append(label + "不同")
    for (eid, result), setup in zip((first, second), setups):
        rate = result.get("actual_sample_rate_Hz")
        if setup.get("sample_rate_Hz") and (not rate or not math.isclose(
                rate, setup["sample_rate_Hz"], rel_tol=.01)):
            issues.append(f"{eid} 采样率与时间列不符")
    a, b = first[1], second[1]
    if not a.get("window_duration_s") or not math.isclose(
            a["window_duration_s"], b.get("window_duration_s") or 0, rel_tol=1e-5):
        issues.append("采样窗不同")
    if a.get("samples") != b.get("samples"):
        issues.append("采样点数不同")
    return issues


def bind_probe(hyp, store):
    """Add an actual resolved PCB anchor, never a guessed net or cross-board pin."""
    loc = hyp["location"]
    if any(k in loc for k in ("ref", "net", "document_uuid")):
        return
    waves = [store.get(e) for e in hyp["evidence"] if store.get(e).get("kind") == "csv"]
    if not waves:
        return
    probe = waves[0].get("probe_location")
    if not probe or any(w.get("probe_location") != probe for w in waves):
        return
    ids = [item["id"] for item in store.items.values()
           if item.get("kind") == "design" and item["name"] == probe["source_file"]]
    if len(ids) != 1:
        return
    loc.update({k: v for k, v in probe.items() if k != "source_file"})
    prefix, separator, tail = loc["label"].partition(" · ")
    label = tail if separator and prefix.lower() in {"tx", "rx", "out", "in", "ch1", "ch2"} else loc["label"]
    loc["label"] = f"{probe['ref']}-{probe['pin']} / {probe['net']} · " + label
    if ids[0] not in hyp["evidence"]:
        hyp["evidence"] = [*hyp["evidence"], ids[0]]
