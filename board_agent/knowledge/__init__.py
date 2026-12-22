"""Local, read-only PCB/PCBA fault knowledge catalog and deterministic matcher.

The catalog covers common schematic, PCB layout, assembly (IPC-A-610 / IPC-7095),
fabrication, RF/IoT, power surge & BMS, analog/ADC, EMC, connector/mechanical,
firmware-interface and measurement-artifact failures, plus niche hardware bring-up
gremlins (MLCC DC bias derating, LDO ESR oscillation, ESD diode parasitic
back-powering, I2C SDA lockup, crystal negative resistance, WLCSP photoelectric
effect, MLCC piezo singing, Head-in-Pillow, Black Pad, Pad Cratering, CAF,
surface ECM dendrites, tin whiskers, flux residue leakage, via barrel cracking,
hot-plug LC overvoltage, scope aliasing & multimeter burden voltage, etc.).

Entries are strictly advisory playbooks and never constitute verified board
evidence; they help both the LLM agent and the deterministic offline mode ask
discriminating bench checks and flag lab-FA boundaries cleanly.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

CATALOG_PATH = Path(__file__).resolve().parent / "fault_catalog.json"

VALID_DOMAINS = (
    "schematic",
    "pcb_layout",
    "assembly",
    "fab_reliability",
    "device_physics",
    "firmware_interface",
    "measurement_artifact",
)
VALID_TIERS = ("common", "niche")
VALID_BOARD_CLASSES = ("A_shoddy", "B_broken", "C_silent")

DOMAIN_LABELS = {
    "schematic": "原理图与逻辑设计",
    "pcb_layout": "PCB 布局布线与 SI/PI",
    "assembly": "PCBA 焊接与装配工艺",
    "fab_reliability": "PCB 制板与材料可靠性",
    "device_physics": "器件物理与疑难杂症",
    "firmware_interface": "软硬边界与接口协议",
    "measurement_artifact": "测试测量伪故障",
}

_TOKEN_RE = re.compile(r"[A-Za-z0-9.\-+]+|[\u4e00-\u9fff]{2,}")

# Broad symptoms that appear in many unrelated descriptions; match them with
# low weight so they don't crowd out specific fault clues.
_GENERIC_TERMS = {
    "不工作", "无响应", "没输出", "无输出", "发热", "发烫", "短路", "开路",
    "纹波", "重启", "死机", "异常", "虚焊", "漏件", "设计缺陷", "噪声",
    "不稳定", "偶发", "探头", "pcb", "ic", "mcu", "u", "r", "c", "l",
}

# Voltage rails, bus names, and package labels are helpful context boosters,
# but must not single-handedly outscore concrete fault symptoms.
_CONTEXT_TERMS = {
    "3v3", "3.3v", "5v", "1.8v", "12v", "24v", "48v",
    "uart", "i2c", "iic", "spi", "usb", "can", "rs485",
    "tx", "rx", "sda", "scl", "mosi", "miso", "swd", "jtag",
    "en", "nrst", "reset", "boot", "boot0", "fb", "vref", "avdd", "vdda",
    "dcdc", "buck", "boost", "ldo", "qfn", "bga", "qfp", "mlcc", "led",
    "mosfet", "adc", "rf", "wifi", "wi-fi", "ble", "fpc", "flash", "sd", "emmc",
    "type-c", "usb-c", "c口", "晶振", "电感", "运放", "光耦", "天线",
}


@lru_cache(maxsize=1)
def load_catalog() -> dict:
    """Load and cache the packaged fault knowledge catalog."""
    data = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("faults"), list):
        raise ValueError("fault_catalog.json 格式无效：缺少 faults 列表")
    return data


def catalog_stats() -> dict:
    """Summary metrics for diagnostics, docs and tests."""
    faults = load_catalog()["faults"]
    by_domain: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    lab_count = 0
    for item in faults:
        dom = item.get("domain", "unknown")
        tier = item.get("tier", "unknown")
        by_domain[dom] = by_domain.get(dom, 0) + 1
        by_tier[tier] = by_tier.get(tier, 0) + 1
        if item.get("lab_escalation"):
            lab_count += 1
    return {
        "version": load_catalog().get("version"),
        "total": len(faults),
        "by_tier": by_tier,
        "by_domain": by_domain,
        "lab_escalation_count": lab_count,
    }


def _require_str(value, name: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"参数 {name} 必须是字符串。")
    return value


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").strip()).lower()


def _extract_tokens(text: str) -> list[str]:
    seen = set()
    tokens = []
    for raw in _TOKEN_RE.findall(text or ""):
        tok = raw.lower()
        if len(tok) < 2 and not raw.isupper():
            continue
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
        # Emit overlapping 2-char Chinese bigrams for fuzzy technical concept overlap
        if not tok.isascii() and len(tok) >= 3:
            for i in range(len(tok) - 1):
                bg = tok[i : i + 2]
                if bg not in seen:
                    seen.add(bg)
                    tokens.append(bg)
    return tokens


def _ascii_word_hit(haystack: str, needle: str) -> bool:
    """Match short ASCII identifiers on alphanumeric boundaries (underscore-friendly)."""
    if not needle:
        return False
    if needle.isascii() and len(needle) <= 4:
        return bool(re.search(r"(?<![a-z0-9])" + re.escape(needle) + r"(?![a-z0-9])",
                              haystack, re.I))
    return needle in haystack


def _keyword_hit(query_text: str, query_compact: str, kw_low: str) -> bool:
    if _ascii_word_hit(query_text, kw_low):
        return True
    if not kw_low.isascii():
        kw_compact = _compact(kw_low)
        if kw_compact and kw_compact in query_compact:
            return True
    return False


def _score_entry(entry: dict, query_text: str, query_compact: str,
                 query_tokens: list[str], comp_text: str) -> tuple[float, list[str]]:
    score = 0.0
    matched_terms: list[str] = []

    # 1. Explicit symptom keywords (highest precision; context/generic terms downweighted)
    for kw in entry.get("symptom_keywords", ()):
        kw_low = kw.lower()
        if not kw_low:
            continue
        if _keyword_hit(query_text, query_compact, kw_low):
            if kw_low in _GENERIC_TERMS:
                weight = 1.4
            elif kw_low in _CONTEXT_TERMS:
                weight = 1.2
            elif len(kw_low) >= 4:
                weight = 5.5
            else:
                weight = 4.2
            score += weight
            matched_terms.append(kw)
        elif not kw_low.isascii() and len(kw_low) >= 4:
            kw_compact = _compact(kw_low)
            overlap = sum(
                1 for tok in query_tokens
                if not tok.isascii() and len(tok) == 2 and tok in kw_compact
                and tok not in _GENERIC_TERMS
            )
            if overlap >= 2 or (overlap == 1 and len(kw_compact) <= 4):
                score += min(2.4, 1.1 * overlap)
                matched_terms.append(f"~{kw}")

    # 2. Direct hit on fault ID or name
    fid = (entry.get("id") or "").lower()
    name_low = _normalize(entry.get("name", ""))
    name_compact = _compact(name_low)
    if fid and fid in query_text:
        score += 10.0
        matched_terms.append(entry["id"])
    name_hits = 0
    for tok in query_tokens:
        if len(tok) < 2:
            continue
        if tok in _GENERIC_TERMS or tok in _CONTEXT_TERMS:
            continue
        if (tok.isascii() and _ascii_word_hit(name_low, tok)) or (not tok.isascii() and tok in name_compact):
            name_hits += 1
            if name_hits <= 3:
                score += 2.0 if len(tok) >= 3 else 1.1
            if tok not in matched_terms:
                matched_terms.append(tok)

    # 3. Related components / nets boost
    comp_haystack = f"{query_text} {comp_text}".strip()
    for rel in entry.get("related_components", ()):
        rel_low = rel.lower()
        if rel_low in _GENERIC_TERMS or len(rel_low) <= 1:
            continue
        if _ascii_word_hit(comp_haystack, rel_low):
            boost = 2.6 if comp_text and _ascii_word_hit(comp_text, rel_low) else 1.0
            score += boost
            if rel not in matched_terms:
                matched_terms.append(rel)

    # 4. Mechanism substring fallback for specific technical tokens
    mech_low = _normalize(entry.get("mechanism", ""))
    mech_hits = 0
    for tok in query_tokens:
        if len(tok) < 3 or tok in _GENERIC_TERMS or tok in _CONTEXT_TERMS:
            continue
        if tok in mech_low and tok not in name_low:
            mech_hits += 1
    if mech_hits:
        score += min(2.7, mech_hits * 0.9)

    return round(score, 2), matched_terms[:8]


def lookup_fault_knowledge(
    *,
    symptom: str = "",
    query: str = "",
    board_class: str = "",
    domain: str = "",
    component_or_net: str = "",
    include_niche: bool = True,
    limit: int = 5,
) -> dict:
    """Search the local PCB/PCBA fault knowledge base deterministically.

    Returns compact, structured playbooks ready for LLM tool consumption and
    offline triage.  Always read-only and never modifies session evidence.
    """
    symptom = _require_str(symptom, "symptom")
    query = _require_str(query, "query")
    board_class = _require_str(board_class, "board_class")
    domain = _require_str(domain, "domain")
    component_or_net = _require_str(component_or_net, "component_or_net")
    if not isinstance(include_niche, bool):
        raise ValueError("参数 include_niche 必须是布尔值（true/false）。")
    if isinstance(limit, bool) or not isinstance(limit, int) or not (1 <= limit <= 10):
        raise ValueError("参数 limit 必须是 1 至 10 的整数。")

    catalog = load_catalog()
    faults = catalog["faults"]

    bc_filter = board_class.strip()
    dom_filter = domain.strip().lower()
    if bc_filter and bc_filter not in VALID_BOARD_CLASSES:
        alias = {"A": "A_shoddy", "B": "B_broken", "C": "C_silent",
                 "烂板": "A_shoddy", "坏板": "B_broken", "隐蔽": "C_silent"}
        bc_filter = alias.get(bc_filter, bc_filter)
        if bc_filter not in VALID_BOARD_CLASSES:
            raise ValueError(f"不支持的故障分类 {board_class}；可用：{', '.join(VALID_BOARD_CLASSES)}")
    if dom_filter and dom_filter not in VALID_DOMAINS:
        raise ValueError(f"不支持的故障域 {domain}；可用：{', '.join(VALID_DOMAINS)}")

    combined_raw = f"{symptom} {query}".strip()
    combined_query = _normalize(combined_raw)
    combined_compact = _compact(combined_raw)
    comp_text = _normalize(component_or_net)
    query_tokens = _extract_tokens(combined_query)

    candidates = []
    for entry in faults:
        if not include_niche and entry.get("tier") == "niche":
            continue
        if bc_filter and entry.get("board_class") != bc_filter:
            continue
        if dom_filter and entry.get("domain") != dom_filter:
            continue

        if combined_query or comp_text:
            score, matched_terms = _score_entry(
                entry, combined_query, combined_compact, query_tokens, comp_text
            )
            if score <= 0:
                continue
        else:
            score, matched_terms = (1.0, [])
        candidates.append((score, entry.get("tier") == "niche", entry, matched_terms))

    candidates.sort(key=lambda item: (-item[0], item[1], item[2]["id"]))

    matches = []
    for score, _, entry, matched_terms in candidates[:limit]:
        matches.append({
            "id": entry["id"],
            "name": entry["name"],
            "domain": entry["domain"],
            "domain_label": DOMAIN_LABELS.get(entry["domain"], entry["domain"]),
            "tier": entry["tier"],
            "board_class": entry["board_class"],
            "category": entry["category"],
            "score": score,
            "matched_terms": matched_terms,
            "mechanism": entry["mechanism"],
            "eda_clues": entry.get("eda_clues", []),
            "discriminating_checks": entry.get("discriminating_checks", []),
            "repair": entry.get("repair", ""),
            "revision": entry.get("revision", ""),
            "verify": entry.get("verify", ""),
            "false_positive_guard": entry.get("false_positive_guard", ""),
            "lab_escalation": entry.get("lab_escalation"),
        })

    return {
        "catalog_version": catalog.get("version"),
        "catalog_total": len(faults),
        "matched": len(matches),
        "matches": matches,
        "note": ("知识库条目仅提供失效机理、区分实验与实验室升级边界，不能直接作为本板已证实结论；"
                 "若采用其中的排查方向，状态一律先写 hypothesis，须结合本板实测证据再升级。"),
    }
