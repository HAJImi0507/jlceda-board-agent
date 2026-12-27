"""Checks tying a claimed observation to the measurement that supports it."""
from __future__ import annotations

import math
import re

from .firmware import uart_instance_key

BAUD_TOLERANCE = 0.05

# ASCII boundaries also work inside Chinese prose and in labels such as USART1_TX.
_TARGETS = {
    "uart": r"(?:LPUART|USART|UART)\d+",
    "i2c": r"(?:I2C|I²C|IIC)\d+",
    "spi": r"SPI\d+",
    "can": r"(?:FDCAN|CAN)\d+",
    "pin": r"P[A-K]\d{1,2}|GPIO(?:_NUM)?_?\d{1,2}",
    "rail": r"V(?:IN|OUT|BUS|CC|DD|DDA|BAT)\d*|3V3|1V8|5V|EN|ENABLE|NRST|RESET",
}
_PATTERNS = {
    kind: re.compile(r"(?<![A-Z0-9.])(?:" + expression + r")(?![A-Z0-9])", re.I)
    for kind, expression in _TARGETS.items()
}


def _names(text, kind):
    names = set()
    for match in _PATTERNS[kind].finditer(text):
        name = match.group().upper().replace("IIC", "I2C").replace("I²C", "I2C")
        if kind == "uart":
            name = str(uart_instance_key(name) or name)
        names.add({"ENABLE": "EN", "RESET": "NRST"}.get(name, name))
    return names


def target_conflict(location, observation, sources):
    """Reject a specific target contradicted by *all* named measured sources."""
    label = " ".join(str(location.get(k) or "") for k in ("label", "net"))
    measured = " ".join(
        str(value) for meta in sources
        for value in [meta.get("point"), *(meta.get("channels") or ()), *(meta.get("rails") or ())]
        if value
    )
    for kind in _PATTERNS:
        claimed = _names(label, kind) or _names(observation, kind)
        if not claimed:
            continue
        actual = _names(measured, kind)
        if actual and not claimed.issubset(actual):
            return ("所述目标 " + "、".join(sorted(claimed - actual))
                    + " 与引用的实测目标 " + "、".join(sorted(actual)) + " 不一致")
    return None


def uart_retest_matches(record, wave):
    """The desk and the model use exactly the same controlled RX acceptance test."""
    baud = record.get("receiver_baud")
    tokens = (record.get("rx_hex") or "").split()
    return bool(
        record.get("only_receiver_changed") is True and record.get("capture_sha256")
        and record["capture_sha256"] == wave.get("sha256")
        and isinstance(baud, int) and not isinstance(baud, bool) and baud > 0
        and len(tokens) >= 3 and all(t == "55" for t in tokens)
        and wave.get("frame") == "0x55 / 8N1" and wave.get("baud")
        and abs(wave["baud"] / baud - 1) <= BAUD_TOLERANCE
        and not target_conflict({"label": record.get("point")}, "", [wave])
    )


_READING = re.compile(
    r"(?<![A-Za-z0-9_.])(?P<number>[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
    r"\s*(?P<unit>m?[Vv](?:[pP]{2})?|m?[Aa]|[kKMm]?(?:Ω|[Oo]hms?))(?![A-Za-z0-9_])"
)
_REFERENCE = re.compile(r"预期|应为|应达到|正常值|额定|标称|阈值|门限|设定|要求|参考值|目标值|工况|限值|[<>≤≥]")
_ACTUAL = re.compile(r"实测|测得|读数|实际|均值|换算|仅为|电压为|电流为|阻值为|峰峰值")


def _quantity(unit):
    lower = unit.lower()
    if lower.endswith("vpp"):
        return "vpp_mV", 1 if lower.startswith("m") else 1000
    if lower.endswith(("v", "a")):
        return "value_" + unit[-1].upper(), .001 if lower.startswith("m") else 1
    return "value_ohm", {"m": .001, "M": 1e6, "k": 1e3, "K": 1e3}.get(unit[0], 1)


def _reading_conflict(location, observation, sources):
    """Check explicit measured values, keeping reference values and rail names separate."""
    location_rails = _names(" ".join(str(location.get(k) or "") for k in ("label", "net")), "rail")
    for clause in re.split(r"[。；;，,、\n（）()]", observation):
        for match in _READING.finditer(clause):
            prefix = clause[:match.start()]
            # A marked nominal value is not a measurement. Later explicit readings can still be checked.
            markers = [(m.start(), False) for m in _REFERENCE.finditer(prefix)]
            markers += [(m.start(), True) for m in _ACTUAL.finditer(prefix)]
            if markers and not max(markers)[1]:
                continue
            if re.match(r"\s*(?:电源|供电|轨|支路|网络|测点|端|输入|输出|对地)", clause[match.end():]):
                continue
            if match.group() == "5V" and "5V" in location_rails and not _ACTUAL.search(prefix):
                continue
            key, scale = _quantity(match["unit"])
            target = _names(prefix, "rail") or location_rails
            values = []
            for meta in sources:
                rail_names = _names(str(meta.get("point") or ""), "rail")
                if target and rail_names and not target.intersection(rail_names):
                    continue
                if key == "value_V":
                    for rail, value in (meta.get("rail_values") or {}).items():
                        if not target or target.intersection(_names(rail, "rail")):
                            values.append(value)
                    if meta.get("mean_V") is not None:
                        values.append(meta["mean_V"])
                if meta.get(key) is not None:
                    values.append(meta[key])
            if not values and not (_ACTUAL.search(prefix) or target):
                continue
            claimed = float(match["number"]) * scale
            # Compare in canonical units. Small formatting differences are allowed.
            if not any(math.isclose(claimed, value, rel_tol=.005, abs_tol=5.01e-7)
                       for value in values):
                return f"所述读数 {match.group()} 与对应测点的已核验数据不符或缺少该项读数"
    return None


def measurement_conflict(location, observation, measured_ids, context, category):
    """Return a reason why this set cannot support a confirmed observation."""
    sources = [context[eid] for eid in measured_ids if isinstance(context.get(eid), dict)]
    if not sources:
        return "没有可核对的实测来源"
    if category in ("漏件", "虚焊", "设计缺陷"):
        return "电气读数无法单独确认具体装配或设计根因，需检查实物并复测"
    conflict = target_conflict(location, observation, sources)
    if conflict:
        return conflict
    conflict = _reading_conflict(location, observation, sources)
    if conflict:
        return conflict
    continuity = {s["continuity"] for s in sources if s.get("continuity")}
    if continuity:
        for state in ("开路", "导通"):
            if re.search(r"(?:实测|测得|呈|确认|结果为)(?:低阻|高阻)?" + state, observation) and not any(
                    state in value for value in continuity):
                return "所述通断状态与引用的通断读数不符"
    text = str(location.get("label") or "") + " " + observation
    if any(m.get("metric") == "sw_retest" for m in sources):
        return "软件复测需通过对应的后端规则，不能借用其他读数确认"
    uart = [m for m in sources if "uart" in (m.get("tasks") or ())]
    rx = [m for m in sources if m.get("metric") == "uart_rx"]
    reception_claim = re.search(
        r"接收(?:端|到|成功|正常)|连续收到|收发速率|乱码|复测(?:通过|验收)|误码率|rx_hex", text, re.I
    )
    if rx or (uart and reception_claim):
        if not any(r.get("kind") == "retest" and uart_retest_matches(r, w) for r in rx for w in uart):
            return "串口接收结论缺少同一条已绑定且通过验收的发送波形和接收复测"
    elif uart:
        for rate in re.findall(r"(?<![\d.])(\d{2,7})\s*(?:baud|bps|波特)", observation, re.I):
            if not any(w.get("baud") and abs(w["baud"] / int(rate) - 1) <= BAUD_TOLERANCE
                       for w in uart if int(rate) > 0):
                return f"声称的 {rate} baud 与解码结果不符，或尚未解出有效帧"
    return None
