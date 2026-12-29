"""Local inspection, an explicit provider allowlist and a record of the permitted scope."""
from __future__ import annotations

import base64
import copy
import io
import hashlib
import json

from .runtime import redact_sensitive_text
from .tools import EvidenceStore, ToolBox


GROUPS = {
    "description": ("本轮描述", "脱敏后的故障描述"),
    "history": ("历史描述", "最近四轮的描述摘录，不包含整份历史报告"),
    "design": ("EDA 工程", "工程概览、位号、网络、图元和一致性查询"),
    "wave": ("采集波形", "文件名、通道、测点、仪器条件及工具解码结果"),
    "software": ("固件和符号", "文件名、源码片段、配置、调试符号与行号"),
    "runtime": ("日志及文本", "日志、崩溃现场、寄存器、其他文本及分析片段"),
    "visual": ("图片和文档", "照片、局部图、选定 PDF 页面和后续局部图查询"),
    "measurements": ("实测与复测", "测点、读数、工况、备注与人工观察"),
    "repairs": ("实物板改动", "生效中的位置及改前改后值，不包含本机备注"),
}
KINDS = {"design": "design", "csv": "wave", "firmware": "software", "symbol_map": "software",
         "image": "visual", "pdf": "visual", "runtime_log": "runtime", "runtime_trace": "runtime",
         "register_snapshot": "runtime", "crash_dump": "runtime", "text": "runtime"}


def group(item):
    if item["id"] == "E0":
        return "description"
    if item.get("measurement_id"):
        return "measurements"
    if isinstance(item.get("detail"), dict) and "physical_changes" in item["detail"]:
        return "repairs"
    return KINDS.get(item.get("kind"))


def selection(data, state):
    raw = data.get("model_scope", state.get("model_scope", list(GROUPS)))
    if not isinstance(raw, list) or not all(isinstance(x, str) and x in GROUPS for x in raw):
        raise ValueError("模型可见范围无效，请重新打开证据体检。")
    return [key for key in GROUPS if key in raw]


def _allowed_context(changes, allowed):
    if "repairs" not in allowed:
        return []
    return [{k: v for k, v in change.items() if k != "design" or "design" in allowed}
            for change in changes]


def limited_inputs(box, allowed, description, history, images):
    """Rebuild from allowed raw evidence only. No shared caches, facts, traces or filesystem access."""
    source = EvidenceStore()
    clean = description if "description" in allowed else "请仅使用指定证据分析。"
    if "history" in allowed and history:
        clean += "\n\n【历史轮次】\n" + history
    changes = _allowed_context(box.as_built, allowed)
    for key, record in box.store.items.items():
        category = group(record)
        if key == "E0":
            source.add({"id": key, "kind": "text", "name": "用户描述", "detail": clean})
            continue
        if category not in allowed or record.get("stale"):
            continue
        # Do not copy a cached probe resolution, data path, derived fact or analysis result.
        item = {k: copy.deepcopy(record[k]) for k in
                ("id", "name", "raw", "kind", "spec", "detail", "verified", "measurement_id", "sha256")
                if k in record}
        if category == "repairs":
            item["detail"] = {"physical_changes": changes}
        if category == "wave":
            if "runtime" not in allowed:
                item.get("spec", {}).pop("sync", None)
            if "design" in allowed and record.get("probe_location"):
                item["probe_location"] = copy.deepcopy(record["probe_location"])
            else:
                for k in ("probe", "resolved_probe"):
                    item.get("spec", {}).pop(k, None)
        if category == "measurements":
            if "wave" not in allowed:
                item["detail"].pop("capture_sha256", None)
            if "history" not in allowed:
                for k in ("check_id", "check_round", "check_answer"):
                    item["detail"].pop(k, None)
        if category == "design" and "description" not in allowed:
            item.pop("detail", None)
        source.add(item)
    isolated = ToolBox(ir=box.ir if "design" in allowed else None, store=source)
    isolated.as_built = changes
    visuals = [p for p in images if "visual" in allowed and p.get("name") in source.items]
    return isolated, clean, visuals


def inventory(data, session, box, description, history, images, scope, memory, active_files,
              physical, max_images):
    rows = []
    present = set()
    image_ids = [im.get("name") for im in images]
    incoming = {hashlib.sha256(raw).hexdigest() for _, raw in active_files}
    for key, record in box.store.items.items():
        category = group(record)
        if category is None:
            raise ValueError("存在未分类材料，无法核对模型可见范围。")
        digest = record.get("sha256", "")
        raw = record.get("raw")
        old = bool(digest and session.has_blob(digest))
        status = ("历史留存" if old and digest not in incoming else "已有副本" if old else
                  "原件仅内存" if digest in memory else "将保存原件" if digest else
                  "图像派生" if category == "visual" else "本机记录")
        stale = bool(record.get("stale"))
        if not stale and (category != "description" or description.strip()):
            present.add(category)
        row = {"id": key, "name": record["name"], "category": category, "kind": record["kind"],
               "storage": status, "size": len(raw) if raw is not None else None, "stale": stale,
               "sha256": digest, "initial_image": key in image_ids[:max_images]}
        if category == "description":
            row["preview"] = description
        elif category == "measurements":
            detail = record.get("detail", {})
            row["preview"] = " · ".join(str(detail[k]) for k in
                ("condition", "observed_result", "note", "change_summary") if detail.get(k))
        elif category == "repairs":
            row["preview"] = "\n".join(f"{v['target']} · {v['before']} → {v['after']}" for v in box.as_built)
        elif category == "wave":
            spec = record.get("spec") or {}
            row["preview"] = " · ".join(str(x) for x in
                (spec.get("point"), spec.get("channel"), spec.get("unit"), spec.get("window")) if x)
        rows.append(row)
    if history:
        present.add("history")
        rows.insert(1, {"id": "H", "name": "历史描述摘录", "category": "history", "storage": "历史留存",
                        "preview": history, "stale": False})
    # The digest binds the local preview to the exact input, not to a specific provider secret.
    fingerprint = {
        "version": 1, "round": len(session.rounds), "rows": rows, "physical": physical,
        "scope_before": session.state.get("model_scope"), "source": session.state["source"],
        "measurements": session.state.get("measurements"), "csv": session.state.get("csv_specs"),
        "target": session.state.get("target_board"), "meta": session.state.get("eda_meta"),
        "regions": data.get("regions"), "pages": data.get("pages"), "pdf_pages": data.get("pdf_pages"),
        "memory": session.state.get("memory_only_software"), "mode": data.get("mode", "auto"),
    }
    packed = json.dumps(fingerprint, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(packed).hexdigest()
    if "preview_digest" in data and data["preview_digest"] != digest:
        raise ValueError("体检后材料、设置或历史轮次已变化，请重新核对发送清单。")
    return {"rows": rows, "round": len(session.rounds), "digest": digest,
            "source": session.state["source"], "memory_only_software": session.state["memory_only_software"],
            "mode": data.get("mode") or "auto", "selected": scope, "image_count": len(images),
            "initial_image_limit": max_images, "groups": [
                {"key": k, "title": v[0], "detail": v[1], "present": k in present}
                for k, v in GROUPS.items()]}


def previews(plan, box, images):
    """Ephemeral UI-only content, created after computing the fingerprint. Never stored."""
    by_id = {p["name"]: p["data"] for p in images}
    for row in plan["rows"]:
        item = box.store.items.get(row["id"], {})
        if row["category"] in ("software", "runtime"):
            text = item.get("detail")
            if isinstance(text, str) and text:
                row["preview"] = redact_sensitive_text(text)[0][:160]
        if row["id"] in by_id:
            from PIL import Image
            with Image.open(io.BytesIO(base64.b64decode(by_id[row["id"]]))) as photo:
                photo.thumbnail((232, 144))
                buffer = io.BytesIO()
                photo.save(buffer, "JPEG", quality=76)
                row["thumbnail"] = base64.b64encode(buffer.getvalue()).decode("ascii")


def footprint(plan, scope, online):
    keys = [x["key"] for x in plan["groups"] if x["present"]]
    permitted = [k for k in keys if online and k in scope]
    private = [k for k in keys if k not in permitted]
    return {"permitted": permitted, "local": private, "limited": bool(online and (private or any(r.get("stale") for r in plan["rows"]))),
            "permitted_ids": [r["id"] for r in plan["rows"] if r["category"] in permitted and not r["stale"]],
            "round": plan["round"], "reviewed": False}


def quality(box, warnings):
    """Report reviewable observations only. No score here can upgrade a fault to confirmed."""
    issues, seen = [], set()

    def add(key, eid, level, text, next_step, action="files"):
        if (key, eid) in seen:
            return
        seen.add((key, eid))
        issues.append({"key": key, "id": eid, "level": level, "text": text, "next": next_step,
                       "action": action})

    if box.ir and len(box.ir.groups()) > 1:
        add("multiple_boards", "", "review", "资料包含多个板号，不能跨板推断。",
            "在附件中选择一块目标板。", "board")
    measurements, waves = 0, 0
    runtime = {r.get("sha256") for r in box.store.items.values()
               if r["kind"] in ("runtime_log", "runtime_trace")}
    for eid, rec in box.store.items.items():
        if rec.get("measurement_id"):
            m = rec["detail"]
            if rec.get("stale"):
                reason = rec.get("stale_reason", "")
                if "读数冲突" in reason:
                    add("conflict", eid, "review", "同轮同测点的读数冲突，本轮暂停采用。",
                        "核对测点和倍率。若工况不同，请分别标注后再分析。", "readings")
                else:
                    add("stale", eid, "review", reason or "此读数已失效。", "请检查记录，必要时重新测量。", "readings")
            else:
                measurements += int(bool(rec.get("verified")))
                limits = m.get("reference")
                if limits and not limits.get("within"):
                    add("outside", eid, "review", "读数超出手填参考范围。", "复核测点、单位和工况后再判断。", "readings")
                if m.get("kind") == "retest" and m.get("metric") in ("uart_rx", "sw_retest") and not m.get("capture_sha256"):
                    add("unbound", eid, "review", "复测记录未关联波形。", "选择对应采集，核对单变量条件后重填。", "readings")
            continue
        if rec.get("kind") != "csv":
            continue
        spec = rec.get("spec") or {}
        wave = box.waveform_analyses.get(eid)
        if not wave:
            try:
                wave = box._read_waveform(eid, None, None, None, None, "auto")
            except (ValueError, KeyError, TypeError, IndexError, ArithmeticError) as exc:
                add("invalid_wave", eid, "review", redact_sensitive_text(str(exc)[:240])[0],
                    "检查时间列、通道、单位与选窗，再次体检。", "wave")
                continue
        if (wave or rec.get("detail") or {}).get("missing_units"):
            add("units", eid, "review", "时间或信号通道缺少单位。", "按仪器导出设置补齐单位，避免猜测。", "wave")
            continue
        flags = wave.get("acquisition_flags", [])
        for key, text, action in flags:
            add(key, eid, "review", text, action, "wave")
        if any(key == "factor" for key, _, _ in flags):
            continue
        waves += 1
        if spec.get("probe") and not rec.get("probe_location"):
            add("probe", eid, "review", "探针无法对应唯一 PCB 位置。", "核对目标板、位号与焊盘编号。", "wave")
        rate = wave.get("actual_sample_rate_Hz")
        setup = spec.get("setup") or {}
        stated = setup.get("sample_rate_Hz")
        if rate and stated and abs(rate/stated-1) > .1:
            add("rate", eid, "review", f"文件时间列推算约 {rate:g} Hz，登记为 {stated:g} Hz。",
                "检查仪器是否抽点导出，或时间单位填写有误。", "wave")
        if wave.get("rise_time_resolution_limited") or wave.get("rise_time_unverifiable"):
            add("rise", eid, "review", "上升沿采样密度不足。", "补采更密的边沿再判断上升时间。地址应答可单独核对。", "wave")
        if wave.get("task") == "reset" and (runtime or spec.get("sync")):
            sync = spec.get("sync") or {}
            if not sync:
                add("sync", eid, "note", "复位波形与日志没有共同时间标记。",
                    "仅分别分析两路记录。如有共同触发事件，可填写同步点。", "wave")
            elif sync["log_sha256"] not in runtime:
                add("sync", eid, "review", "原同步点绑定的日志已缺失或变更。",
                    "重新选择日志并确认共同触发点，不能沿用旧时间差。", "wave")
        if wave.get("task") == "reset" and (wave.get("max_gap_ms") or 0) > 10:
            add("gap", eid, "review", f"复位采样最大间隔 {wave['max_gap_ms']:g} ms。",
                "该间隙可能漏掉短脉冲。结合复位脉宽与验收窗口重新采集。", "wave")
        if wave.get("task") == "ripple":
            missing = [name for k, name in (("input_V", "输入电压"), ("load_mA", "负载"),
                       ("bandwidth_MHz", "带宽"), ("probe", "探头"), ("coupling", "耦合"),
                       ("sample_rate_Hz", "采样率")) if setup.get(k) in (None, "")]
            if missing:
                add("setup", eid, "review", "缺少" + "、".join(missing) + "。", "补齐本次采集条件再比较纹波。", "wave")
    if not measurements and not waves:
        add("no_bench", "", "note", "本轮没有可用于复算的波形或有效实测。", "可先分析已有资料，补测后再验证。", "readings")
    if any("凭据" in w for w in warnings):
        add("secrets", "", "review", "文本检测到疑似凭据，已对摘要做脱敏。", "核对源文件和描述，敏感材料可限制为仅本机。", "scope")
    return {"issues": issues, "waves": waves, "measurements": measurements,
            "review": sum(item["level"] == "review" for item in issues)}


def caution(report, health):
    """Qualify uncertain analogue measurements without overturning independent evidence."""
    cautions = {i["id"]: i for i in health["issues"]
                if i["key"] in {"plateau", "uneven", "sparse_bits", "rate"}}
    for hypothesis in report.get("hypotheses", ()):
        relevant = [cautions[k] for k in hypothesis.get("evidence", ()) if k in cautions]
        if not relevant or hypothesis.get("status") != "hypothesis":
            continue
        if hypothesis.get("confidence") == "high":
            hypothesis["confidence"] = "medium"
        message = relevant[0]["text"]
        if message not in hypothesis.get("counter_evidence", ""):
            hypothesis["counter_evidence"] = message + hypothesis.get("counter_evidence", "")


def describe(audit):
    if not audit:
        return []
    lines = ["### 证据体检与模型范围", ""]
    health = audit["quality"]
    lines.append(f"可复算波形 {health['waves']} 份，有效实测 {health['measurements']} 条。")
    for issue in health["issues"]:
        lines.append(f"- {issue['id']} {issue['text']}{issue['next']}")
    scope = audit["scope"]
    def titles(keys):
        return "、".join(GROUPS[k][0] for k in keys if k in GROUPS) or "无"
    lines += ["", "允许交给模型的类别 · " + titles(scope["permitted"]),
              "仅本机类别 · " + titles(scope["local"]), ""]
    if scope.get("limited"):
        lines += ["本轮只允许部分资料用于模型分析。主结论由本机完整材料计算。", ""]
    if audit.get("second_opinion"):
        lines += ["#### 限定范围内的模型意见", "", audit["second_opinion"]["summary"], ""]
        lines += ["- " + item for item in audit["second_opinion"]["checks"]]
    return lines + [""]
