"""Read-only deterministic runtime log & JSONL event stream analyzer.

Pure Python standard library.  Scans serial boot logs, structured JSONL event
streams, HAL error/timeout records, reset causes, and fault banners with strict
size/line budgets and automatic credential redaction.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import statistics

MAX_RUNTIME_BYTES = 8 * 1024 * 1024
MAX_RUNTIME_LINES = 20_000
MAX_MAP_BYTES = 16 * 1024 * 1024
MAX_MAP_LINES = 80_000
MAX_LINE_CHARS = 2000
MAX_EVENTS = 200

_SECRET_KEY_ALT = (
    r"(?:password|passwd|pwd|psk|wifi[_-]?pass(?:word)?|secret|client[_-]?secret|"
    r"api[_-]?key|access[_-]?token|refresh[_-]?token|auth[_-]?token|private[_-]?key|token)"
)
_SECRET_PATTERNS = (
    # JSON / quoted key-value: "access_token": "secret123" or "my_api_key": "xyz"
    (re.compile(r'(?i)("[A-Za-z0-9_.-]*' + _SECRET_KEY_ALT + r'[A-Za-z0-9_.-]*"\s*:\s*")([^"]+)(")'), r"\1***\3"),
    # Quoted assignment: password="secret 123" or token='abc'
    (re.compile(r"(?i)(\b[A-Za-z0-9_.-]*" + _SECRET_KEY_ALT + r"\b\s*[:=]\s*[\"'])([^\"'\n]+)([\"'])"), r"\1***\3"),
    # C #define macro: #define API_KEY "secret123" or #define WIFI_PASS mypass
    (re.compile(r'(?i)(#\s*define\s+[A-Za-z0-9_]*' + _SECRET_KEY_ALT + r'[A-Za-z0-9_]*\s+)(?:"([^"]+)"|\'([^\']+)\'|([^\s/]+))'), r'\1"***"'),
    # Unquoted assignment: password=secret123 or api_key: abc
    (re.compile(r"(?i)(\b[A-Za-z0-9_.-]*" + _SECRET_KEY_ALT + r"\b\s*[:=]\s*)([^\s,;\"']+)"), r"\1***"),
    # HTTP Authorization tokens
    (re.compile(r"(?i)((?:Bearer|Basic)\s+)([A-Za-z0-9._\-+/=]{6,})"), r"\1***"),
    # Arduino / ESP WiFi.begin("ssid", "password") credential call
    (re.compile(r'(?i)(\bWiFi\d*\.begin\s*\(\s*"[^"]*"\s*,\s*")([^"]+)(")'), r"\1***\3"),
)

_BOOT_RE = re.compile(r"\b(?:BOOT|SYSTEM\s+BOOT|POWER[- ]?ON|MCU\s+START|rst:0x[0-9a-f]+|ets\s+[A-Z][a-z]{2})\b", re.I)
_RESET_CAUSE_RE = re.compile(
    r"\b(IWDGRSTF?|WWDGRSTF?|BORRSTF?|PORRSTF?|PINRSTF?|SFTRSTF?|LPWRRSTF?"
    r"|POWERON_RESET|TG0WDT_SYS_RESET|TG1WDT_SYS_RESET|RTCWDT_SYS_RESET|BROWNOUT_RESET)\b"
    r"(?:\s*[:=]\s*([01]|true|false))?",
    re.I,
)
_HAL_STATUS_RE = re.compile(r"\b(HAL_OK|HAL_ERROR|HAL_BUSY|HAL_TIMEOUT)\b")
_ASSERT_RE = re.compile(
    r"(?:assert_failed|configASSERT|Assertion\s+failed)\s*[:(]?\s*([^\n]{0,160})",
    re.I,
)
_FAULT_RE = re.compile(
    r"\b(HardFault|MemManage|BusFault|UsageFault|Guru\s+Meditation\s+Error|Core\s+\d+\s+panic|Stack\s+overflow)\b",
    re.I,
)
_PERIPH_TOKEN_RE = re.compile(r"\b((?:LP)?USART?\d+|I2C\d+|SPI\d+|TIM\d+|DMA\d+|CAN\d+|ADC\d+)\b", re.I)
_CLOCK_LOG_RE = re.compile(
    r"\b(SYSCLK(?:_HZ)?|HCLK(?:_HZ)?|APB1(?:_HZ)?|APB2(?:_HZ)?|PCLK1|PCLK2|CLK)\s*[:=]\s*(\d+(?:\.\d+)?)\s*(MHz|kHz|Hz)?\b",
    re.I,
)
_BUILD_ID_RE = re.compile(r"\b(?:(?:gnu[_-]?)?build[_-]?id|fw[_-]?ver(?:sion)?|commit)\s*[:=]\s*([A-Za-z0-9._\-]{2,128})", re.I)
_I2C_ADDR_LOG_RE = re.compile(
    r"\bI2C\d*\b.*?(?:addr(?:ess)?|dev)\s*[:=]?\s*(0x[0-9a-fA-F]{2}|\d{1,3}).*?\b(NACK|ACK|TIMEOUT|ERROR|OK)\b",
    re.I,
)
_UART_BAUD_LOG_RE = re.compile(
    r"\b((?:LP)?USART?\d+|UART)\b.*?(?:baud(?:rate)?)\s*[:=]?\s*(\d{3,7})",
    re.I,
)
_HEX_REG_RE = re.compile(
    r"\b(CFSR|HFSR|MMFAR|BFAR|AFSR|DFSR|SHCSR|PC|LR|SP|MSP|PSP|PSR|XPSR|R0|R1|R2|R3|R12|EXCVADDR|A0|RCC_CSR|RCC_RSR|SCB_VTOR|VTOR|FLASH_SR|CAN_ESR|MEPC|MTVAL|RA)\b\s*[:=]\s*(?:0[xX])?([0-9a-fA-F]{4,8})\b"
    r"|\b(EXCCAUSE|MCAUSE)\b\s*[:=]\s*(?:0[xX])?([0-9a-fA-F]{1,8})\b",
    re.I,
)
_ESP32_PANIC_RE = re.compile(
    r"Guru\s+Meditation\s+Error\s*:\s*Core\s+(\d+)\s+panic'?ed\s*\(([^)]+)\)",
    re.I,
)
_ESP32_RST_RE = re.compile(r"\brst\s*:\s*(0x[0-9a-fA-F]+)\s*\(([A-Z0-9_]+)\)", re.I)
_ESP32_BACKTRACE_RE = re.compile(r"\bBacktrace\s*:\s*((?:0x[0-9a-fA-F]+:0x[0-9a-fA-F]+\s*)+)", re.I)
_TS_PREFIX_RE = re.compile(
    r"^\s*\[\s*(\d{1,16}(?:\.\d{1,12})?)\s*(ms|s|us|µs|μs)?\s*\]",
    re.I,
)
# Stage 3 (P2) runtime patterns: RTOS, state machine, Flash/EEPROM, CAN/RS485/USB
_RTOS_STACK_OVERFLOW_RE = re.compile(
    r"(?:stack\s+overflow\s+(?:in\s+task\s+|detected(?:\s+in\s+task)?\s*)?|vApplicationStackOverflowHook\s*\(\s*)([A-Za-z0-9_.-]+)?",
    re.I,
)
_RTOS_HWM_RE = re.compile(
    r"(?:task\s*[:=]?\s*([A-Za-z0-9_.-]+).*?)?(?:HighWaterMark|hwm|stack[_\s]free)\s*[:=]\s*(\d+)\b",
    re.I,
)
_RTOS_TASK_WDT_RE = re.compile(
    r"(?:Task\s+watchdog\s+got\s+triggered|task_wdt.*?did\s+not\s+reset\s+the\s+watchdog)(?:.*?:\s*([A-Za-z0-9_, .-]+))?",
    re.I,
)
_RTOS_ISR_PRIO_ASSERT_RE = re.compile(
    r"(?:ucMaxSysCallPriority|vPortValidateInterruptPriority|configASSERT.*?(?:priority|port\.c))",
    re.I,
)
_RTOS_DEADLOCK_RE = re.compile(
    r"\b(mutex\s+timeout|deadlock|priority\s+inversion|semaphore\s+timeout)\b",
    re.I,
)
_STATE_TEXT_RE = re.compile(
    r"\b(?:state|fsm_state)\s*[:=]\s*([A-Za-z0-9_.-]+)(?:.*?(?:wait(?:ing_for)?)\s*[:=]\s*([A-Za-z0-9_.-]+))?",
    re.I,
)
_FLASH_ERR_RE = re.compile(
    r"\b(PGERR|WRPRTERR|PGSERR|PGPERR|PGAERR|FLASH_ERROR|eeprom\s+(?:write\s+)?nack|nvs\s+corrupt|flash\s+(?:write|erase)\s+fail)\b"
    r"|\b(?:flash|eeprom|nvs|sector|page|config|param)[^\n]{0,40}\b(CRC\s+mismatch|magic\s+invalid|0xFFFFFFFF)\b"
    r"|\b(CRC\s+mismatch|magic\s+invalid|0xFFFFFFFF)\b[^\n]{0,40}\b(?:flash|eeprom|nvs|sector|page|config|param)\b",
    re.I,
)
_CAN_ERR_RE = re.compile(
    r"\b(CAN\d*\s+.*?(?:BUS[_\s-]?OFF|BOFF|EPVF|EWG|ACK\s+err|stuff\s+err|error\s+passive)|HAL_CAN_ERROR_[A-Z0-9_]+|BUS[_\s-]?OFF|TEC\s*=\s*(\d+))",
    re.I,
)
_USB_ERR_RE = re.compile(
    r"\b(USBD_FAIL|PCD_ERROR|USB\s+.*?(?:enum(?:eration)?\s+fail|device\s+descriptor|not\s+recognized|overcurrent|suspend\s+stuck))\b",
    re.I,
)
_RS485_ERR_RE = re.compile(
    r"\b(RS485\s+.*?(?:CRC\s+err|frame\s+truncat|framing\s+err|tail\s+byte\s+lost|short\s+frame|missing\s+last\s+byte))\b",
    re.I,
)

# Cortex-M CFSR bit masks (ARMv7-M Architecture Reference Manual)
_MMFSR_BITS = (
    (0x01, "IACCVIOL", "指令访问违例（从不可执行区取指）"),
    (0x02, "DACCVIOL", "数据访问违例（非法内存地址读写）"),
    (0x08, "MUNSTKERR", "异常返回出栈时 MemManage 错误"),
    (0x10, "MSTKERR", "异常入栈时 MemManage 错误（常见于栈溢出撞击 MPU 保护区）"),
    (0x20, "MLSPERR", "浮点惰性状态保存 MemManage 错误"),
    (0x80, "MMARVALID", "MMFAR 中保存了有效故障地址"),
)
_BFSR_BITS = (
    (0x01, "IBUSERR", "取指总线错误"),
    (0x02, "PRECISERR", "精确数据总线错误（压栈 PC 即触发指令，若 BFARVALID=1 则 BFAR 为故障地址）"),
    (0x04, "IMPRECISERR", "不精确数据总线错误（常见于写缓冲延迟生效、外设时钟未开或越界写）"),
    (0x08, "UNSTKERR", "异常返回出栈总线错误"),
    (0x10, "STKERR", "异常入栈总线错误（常见于主栈 MSP/PSP 溢出踩出 SRAM）"),
    (0x20, "LSPERR", "浮点惰性状态保存总线错误"),
    (0x80, "BFARVALID", "BFAR 中保存了有效故障地址"),
)
_UFSR_BITS = (
    (0x0001, "UNDEFINSTR", "未定义指令（常见于函数指针损坏或跳入未初始化/擦除区）"),
    (0x0002, "INVSTATE", "非法执行状态（常见于 Thumb 位 T=0，函数指针最低位未置 1）"),
    (0x0004, "INVPC", "非法 PC 加载（异常返回 EXC_RETURN 损坏）"),
    (0x0008, "NOCP", "协处理器不可用（常见于编译启用 FPU 但未使能 CPACR）"),
    (0x0100, "UNALIGNED", "非对齐内存访问"),
    (0x0200, "DIVBYZERO", "除零异常（已启用 DIV_0_TRP）"),
)
_HFSR_BITS = (
    (0x00000002, "VECTTBL", "读取中断向量表时发生总线错误（常见于 VTOR 地址错配）"),
    (0x40000000, "FORCED", "由 MemManage/BusFault/UsageFault 升级而来（见 CFSR）"),
    (0x80000000, "DEBUGEVT", "调试事件触发的 HardFault"),
)
_STM32_RCC_CSR_BITS = (
    (1 << 25, "OBLRSTF"),
    (1 << 26, "PINRSTF"),
    (1 << 27, "PORRSTF"),
    (1 << 28, "SFTRSTF"),
    (1 << 29, "IWDGRSTF"),
    (1 << 30, "WWDGRSTF"),
    (1 << 31, "LPWRRSTF"),
)
# STM32H7 RCC_RSR reset status register bit masks
_STM32H7_RCC_RSR_BITS = (
    (1 << 21, "BORRSTF"),
    (1 << 22, "PINRSTF"),
    (1 << 23, "PORRSTF"),
    (1 << 24, "SFTRSTF"),
    (1 << 26, "IWDG1RSTF"),
    (1 << 28, "WWDG1RSTF"),
    (1 << 30, "LPWRRSTF"),
)
# RISC-V standard synchronous exception codes (ESP32-C3 / C6 / CH32V)
_RISCV_MCAUSE_EXCEPTIONS = {
    0: ("INST_ADDR_MISALIGNED", "指令地址未对齐异常"),
    1: ("INST_ACCESS_FAULT", "指令访问错误（从不可执行区取指）"),
    2: ("ILLEGAL_INSTRUCTION", "非法指令（常见于函数指针损坏或跳入擦除 Flash 区）"),
    3: ("BREAKPOINT", "调试断点异常"),
    4: ("LOAD_ADDR_MISALIGNED", "数据加载地址未对齐"),
    5: ("LOAD_ACCESS_FAULT", "数据加载访问错误（空指针/非法外设地址读）"),
    6: ("STORE_ADDR_MISALIGNED", "数据存储地址未对齐"),
    7: ("STORE_ACCESS_FAULT", "数据存储访问错误（空指针/越界写或只读区写）"),
}


def decode_riscv_fault(registers: dict[str, int]) -> dict | None:
    """Deterministically decode RISC-V MEPC/MCAUSE/MTVAL/RA panic registers (ESP32-C3/C6)."""
    norm = {k.upper(): int(v) for k, v in registers.items() if isinstance(v, int)}
    if "MCAUSE" not in norm:
        return None
    mcause = norm["MCAUSE"]
    is_irq = bool(mcause & 0x80000000)
    code = mcause & 0x7FFFFFFF
    if is_irq:
        return None
    exc_name, exc_desc = _RISCV_MCAUSE_EXCEPTIONS.get(
        code, (f"EXC_{code}", f"RISC-V 同步异常码 {code}")
    )
    out: dict = {
        "architecture": "riscv",
        "mcause_hex": f"0x{mcause:08X}",
        "exception_code": code,
        "exception_name": exc_name,
        "meaning": exc_desc,
    }
    if "MEPC" in norm:
        out["mepc"] = norm["MEPC"]
        out["mepc_hex"] = f"0x{norm['MEPC']:08X}"
    if "MTVAL" in norm:
        out["mtval_hex"] = f"0x{norm['MTVAL']:08X}"
    if "RA" in norm:
        out["ra"] = norm["RA"]
        out["ra_hex"] = f"0x{norm['RA']:08X}"
    return out

# GNU ld & Keil ARMCC .map patterns
_GCC_SECTION_RE = re.compile(
    r"^\s*\.(?:text|rodata|data|bss|isr_vector|ramfunc)(?:\.([A-Za-z_][\w$.]*))?\s+(0x[0-9a-fA-F]+)\s+(0x[0-9a-fA-F]+)\s+(.*)$"
)
_GCC_SECTION_NAME = re.compile(
    r"^\s*\.(?:text|rodata|data|bss|isr_vector|ramfunc)(?:\.[A-Za-z_][\w$.]*)?\s*$"
)
_GCC_SYMBOL_RE = re.compile(
    r"^\s{10,}(0x[0-9a-fA-F]+)\s+([A-Za-z_][\w$]*)\s*$"
)
_KEIL_SYMBOL_RE = re.compile(
    r"^\s*([A-Za-z_][\w$]*)\s+(0x[0-9a-fA-F]+)\s+(?:Thumb|ARM)\s+Code\s+(\d+)\s+(\S+)"
)


def decode_cortex_m_fault(registers: dict[str, int]) -> dict | None:
    """Deterministically decode Cortex-M CFSR/HFSR/MMFAR/BFAR/PC/LR fault registers."""
    norm = {k.upper(): int(v) for k, v in registers.items() if isinstance(v, int)}
    if not any(k in norm for k in ("CFSR", "HFSR", "MMFAR", "BFAR")):
        return None

    cfsr = norm.get("CFSR", 0)
    hfsr = norm.get("HFSR", 0)
    mmfsr = cfsr & 0xFF
    bfsr = (cfsr >> 8) & 0xFF
    ufsr = (cfsr >> 16) & 0xFFFF

    flags: list[dict] = []
    fault_classes: list[str] = []
    for mask, name, desc in _MMFSR_BITS:
        if mmfsr & mask:
            flags.append({"reg": "MMFSR", "bit": name, "meaning": desc})
            if name != "MMARVALID" and "MemManage" not in fault_classes:
                fault_classes.append("MemManage")
    for mask, name, desc in _BFSR_BITS:
        if bfsr & mask:
            flags.append({"reg": "BFSR", "bit": name, "meaning": desc})
            if name != "BFARVALID" and "BusFault" not in fault_classes:
                fault_classes.append("BusFault")
    for mask, name, desc in _UFSR_BITS:
        if ufsr & mask:
            flags.append({"reg": "UFSR", "bit": name, "meaning": desc})
            if "UsageFault" not in fault_classes:
                fault_classes.append("UsageFault")
    for mask, name, desc in _HFSR_BITS:
        if hfsr & mask:
            flags.append({"reg": "HFSR", "bit": name, "meaning": desc})

    out: dict = {
        "architecture": "cortex_m",
        "registers": {k: f"0x{v:08X}" for k, v in sorted(norm.items())},
        "fault_classes": fault_classes or (["HardFault"] if hfsr else []),
        "flags": flags,
    }
    if (mmfsr & 0x80) and "MMFAR" in norm:
        out["fault_address"] = f"0x{norm['MMFAR']:08X}"
        out["fault_address_source"] = "MMFAR"
    elif (bfsr & 0x80) and "BFAR" in norm:
        out["fault_address"] = f"0x{norm['BFAR']:08X}"
        out["fault_address_source"] = "BFAR"

    if "PC" in norm:
        out["pc"] = norm["PC"]
        out["pc_hex"] = f"0x{norm['PC']:08X}"
    if "LR" in norm:
        lr = norm["LR"]
        out["lr"] = lr
        out["lr_hex"] = f"0x{lr:08X}"
        if (lr & 0xFFFFFF00) == 0xFFFFFF00:
            low = lr & 0x0F
            if low == 0x1:
                out["exc_return_mode"] = "Handler模式(嵌套中断, MSP)"
            elif low == 0x9:
                out["exc_return_mode"] = "Thread模式(MSP)"
            elif low == 0xD:
                out["exc_return_mode"] = "Thread模式(PSP/RTOS任务栈)"
    return out


def parse_symbol_map(evidence_id: str, file_name: str, raw: bytes, *,
                     sha256: str | None = None) -> dict:
    """Parse GNU ld or Keil ARMCC ``.map`` files into address-sorted function symbols.

    Never invents source file line numbers (``.map`` lacks DWARF debug lines).
    """
    if file_name.lower().endswith((".elf", ".axf")):
        from .debug_image import DebugFormatError, parse_debug_image
        try:
            return parse_debug_image(evidence_id, file_name, raw, sha256)
        except DebugFormatError as exc:
            # A damaged or unsupported image must not suppress register decoding.
            return {"evidence_id": evidence_id, "file": file_name, "format": "unsupported",
                    "symbols": [], "source_line_available": False, "notes": [str(exc)]}
    truncated = len(raw) > MAX_MAP_BYTES
    body = raw[:MAX_MAP_BYTES] if truncated else raw
    text = _decode_bytes(body)
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    if total_lines > MAX_MAP_LINES:
        truncated = True
        scan_lines = all_lines[:MAX_MAP_LINES]
    else:
        scan_lines = all_lines

    symbols: list[dict] = []
    seen: set[tuple[int, str]] = set()
    current_sec_start = 0
    current_sec_end: int | None = None
    pending_section = ""
    current_obj: str = ""
    fmt = "unknown"
    vector_table_addr: int | None = None

    for line in scan_lines:
        # GNU ld wraps long input-section names onto the preceding line.
        # Consume at most one continuation, never pair across unrelated records.
        if pending_section:
            joined = pending_section + " " + line.lstrip()
            pending_section = ""
            if _GCC_SECTION_RE.match(joined):
                line = joined
        if _GCC_SECTION_NAME.fullmatch(line):
            pending_section = line.strip()
            current_sec_end = None
            continue
        if line.lstrip().startswith("."):
            current_sec_end = None
        m_keil = _KEIL_SYMBOL_RE.match(line)
        if m_keil:
            fmt = "keil_armcc"
            name = m_keil.group(1)
            addr = int(m_keil.group(2), 16) & ~1  # Clear Thumb bit
            size = int(m_keil.group(3))
            obj = m_keil.group(4)
            if name in ("__Vectors", "g_pfnVectors") and vector_table_addr is None and addr > 0:
                vector_table_addr = addr
            if (addr, name) not in seen and addr > 0:
                seen.add((addr, name))
                symbols.append({
                    "name": name, "addr": addr, "addr_hex": f"0x{addr:08X}",
                    "size": max(size, 2), "object": obj,
                })
            continue

        m_sec = _GCC_SECTION_RE.match(line)
        if m_sec:
            fmt = "gnu_ld"
            sec_sym = m_sec.group(1)
            addr = int(m_sec.group(2), 16)
            size = int(m_sec.group(3), 16)
            obj = m_sec.group(4).strip()[:120]
            current_sec_start = addr
            current_sec_end = addr + size if size > 0 else None
            current_obj = obj
            if ".isr_vector" in line and vector_table_addr is None and addr > 0:
                vector_table_addr = addr
            if sec_sym and size > 0 and addr > 0 and (addr, sec_sym) not in seen:
                seen.add((addr, sec_sym))
                symbols.append({
                    "name": sec_sym, "addr": addr, "addr_hex": f"0x{addr:08X}",
                    "size": size, "object": obj,
                })
            continue

        m_sym = _GCC_SYMBOL_RE.match(line)
        if m_sym and current_sec_end is not None:
            fmt = "gnu_ld"
            addr = int(m_sym.group(1), 16)
            name = m_sym.group(2)
            if name in ("g_pfnVectors", "__Vectors", "_isr_vector") and vector_table_addr is None and addr > 0:
                vector_table_addr = addr
            if 0 < addr and current_sec_start <= addr < current_sec_end and (addr, name) not in seen:
                seen.add((addr, name))
                symbols.append({
                    "name": name, "addr": addr, "addr_hex": f"0x{addr:08X}",
                    "size": max(2, current_sec_end - addr), "object": current_obj,
                })

    symbols.sort(key=lambda s: (s["addr"], -s["size"]))
    return {
        "evidence_id": evidence_id,
        "file": file_name,
        "sha256": sha256 or hashlib.sha256(raw).hexdigest(),
        "format": fmt,
        "total_lines": total_lines,
        "truncated": truncated,
        "symbol_count": len(symbols),
        "symbols": symbols,
        "vector_table_addr": vector_table_addr,
        "vector_table_addr_hex": f"0x{vector_table_addr:08X}" if vector_table_addr is not None else None,
        "source_line_available": False,
        "note": "符号表仅提供链接地址到函数/对象符号区间映射，不含 DWARF 调试行号，绝不推算或伪造源码行号。",
    }


def _select_images(maps, ids, architecture):
    """A human release tag is not necessarily a GNU build ID."""
    fingerprints = {str(v).lower().removeprefix("0x") for v in ids
                    if re.fullmatch(r"(?:0x)?[0-9a-f]{8,128}", str(v), re.I)}
    usable, matched, notes = {}, {}, []
    for mid, image in maps.items():
        notes.extend(f"{mid} {note}" for note in image.get("notes", ()))
        if image.get("format") == "unsupported":
            continue
        if architecture and image.get("machine") not in (None, architecture):
            notes.append(f"{mid} 的指令集与异常现场不符，未用于定位。")
            continue
        fingerprint = image.get("gnu_build_id")
        if fingerprint and fingerprints:
            if {fingerprint} == fingerprints:
                matched[mid] = image
            else:
                notes.append(f"{mid} 的构建编号与日志不一致或日志混合多个构建，未用于定位。")
            continue
        usable[mid] = image
    if matched:
        return matched, True, notes
    if len(fingerprints) > 1:
        return {}, False, notes + ["日志中包含多个构建编号，请按构建拆分后再定位。"]
    if any(m.get("format") == "elf32" for m in usable.values()):
        notes.append("缺少可比对的 GNU 构建编号，请确认映像与运行中的程序一致。")
    return usable, False, notes


def resolve_address_in_maps(addr: int, symbol_maps: dict[str, dict]) -> dict | None:
    """Resolve an address to an unambiguous function and, when present, its line table."""
    if not isinstance(addr, int) or addr <= 0:
        return None
    target = addr & ~1  # Normalize Cortex-M Thumb bit 0
    best = None
    for mid, mdata in symbol_maps.items():
        syms = mdata.get("symbols") or ()
        # Prefer exact range hit [s.addr, s.addr + s.size)
        for s in syms:
            start = s["addr"]
            end = start + (s["size"] if mdata.get("format") == "elf32" else max(s.get("size") or 0, 2))
            if start <= target < end:
                if best and mdata.get("format") == "elf32" and best["symbol"] != s["name"]:
                    return None
                if best is not None and best["map_evidence_id"] != mid:
                    # Different builds can have overlapping flash address ranges.
                    # Choosing the nearest symbol across such files is unsound.
                    return None
                offset = target - start
                if best is None or offset < best["offset"]:
                    best = {
                        "map_evidence_id": mid,
                        "map_file": mdata.get("file"),
                        "symbol": s["name"],
                        "symbol_addr": s["addr_hex"],
                        "offset": offset,
                        "offset_hex": f"+0x{offset:X}",
                        "object": s.get("object") or "",
                        "source_line_available": False,
                    }
    if best:
        image = symbol_maps[best["map_evidence_id"]]
        if image.get("format") == "elf32":
            best.update(format="elf32", machine=image["machine"], gnu_build_id=image.get("gnu_build_id", ""))
            # Half-open ranges deliberately leave gaps between DWARF sequences.
            matches = {(path, line, column) for left, right, path, line, column in image["rows"]
                       if left <= target < right}
            if len(matches) == 1:
                filename, line, column = matches.pop()
                best.update(source_line_available=True, source_file=filename, line=line, column=column)
    return best


def redact_sensitive_text(text: str) -> tuple[str, int]:
    """Deterministically mask passwords, Wi-Fi PSKs, API keys and bearer tokens."""
    out = text
    count = 0
    for pattern, repl in _SECRET_PATTERNS:
        out, n = pattern.subn(repl, out)
        count += n
    return out, count


def _find_json_key_line(lines: list[str], key: str) -> int:
    pat = re.compile(r'"' + re.escape(key) + r'"\s*:', re.I)
    for idx, ln in enumerate(lines, 1):
        if pat.search(ln):
            return idx
    return 1


def _decode_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _to_hz(value: float, unit: str | None) -> int:
    u = (unit or "hz").lower()
    if u == "mhz":
        return int(round(value * 1_000_000))
    if u == "khz":
        return int(round(value * 1_000))
    return int(round(value))


def _norm_periph(token: str | None) -> str | None:
    if not token:
        return None
    up = str(token).strip().upper()
    m = re.fullmatch(r"UART(\d+)", up)
    if m:
        return f"USART{m.group(1)}"
    return up


def analyze_runtime_evidence(evidence_id: str, file_name: str, raw: bytes, *,
                             sha256: str | None = None,
                             task: str = "auto",
                             peripheral: str | None = None,
                             symbol_maps: dict[str, dict] | None = None) -> dict:
    """Deterministically parse runtime logs (`.log`/`.txt`), crash dumps, JSONL traces, or register snapshots."""
    truncated = len(raw) > MAX_RUNTIME_BYTES
    body = raw[:MAX_RUNTIME_BYTES] if truncated else raw
    text = _decode_bytes(body)
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    if total_lines > MAX_RUNTIME_LINES:
        truncated = True
        scan_lines = all_lines[:MAX_RUNTIME_LINES]
    else:
        scan_lines = all_lines

    target_periph = _norm_periph(peripheral)
    lower_name = file_name.lower()
    is_jsonl_ext = lower_name.endswith(".jsonl")
    is_snapshot_ext = lower_name.endswith(".snapshot.json")
    json_line_count = 0
    text_line_count = 0
    redacted_count = 0

    boot_events: list[dict] = []
    boot_timestamps_ms: list[float] = []
    build_ids: list[str] = []
    run_ids: list[str] = []
    reset_causes: list[dict] = []
    clocks_reported: list[dict] = []
    peripheral_events: list[dict] = []
    i2c_events: list[dict] = []
    uart_events: list[dict] = []
    errors: list[dict] = []
    faults: list[dict] = []
    hal_status_counts: dict[str, int] = {}
    extracted_registers: dict[str, int] = {}
    register_lines: dict[str, int] = {}
    esp32_panics: list[dict] = []
    backtrace_addrs: list[dict] = []
    # Stage 3 (P2) runtime structures
    rtos_events: list[dict] = []
    state_history: list[dict] = []
    flash_eeprom_errors: list[dict] = []
    bus_errors: list[dict] = []

    def _add_unique(lst: list[str], val: str | None):
        if val and val not in lst:
            lst.append(val)

    # Support whole-file JSON register snapshot (.snapshot.json)
    if is_snapshot_ext:
        try:
            snap = json.loads(text)
            if isinstance(snap, dict):
                _add_unique(build_ids, str(snap.get("gnu_build_id") or snap.get("build_id") or "").strip())
                _add_unique(run_ids, str(snap["run_id"]).strip() if snap.get("run_id") else None)
                regs_obj = snap.get("registers") if isinstance(snap.get("registers"), dict) else snap
                for rk, rv in regs_obj.items():
                    if not isinstance(rk, str):
                        continue
                    rk_up = rk.strip().upper()
                    if rk_up == "SCB_VTOR":
                        rk_up = "VTOR"
                    if rk_up in ("CFSR", "HFSR", "MMFAR", "BFAR", "AFSR", "PC", "LR", "SP", "MSP", "PSP", "PSR", "XPSR", "RCC_CSR", "RCC_RSR", "VTOR", "FLASH_SR", "CAN_ESR", "MEPC", "MCAUSE", "MTVAL", "RA"):
                        rk_ln = _find_json_key_line(all_lines, rk)
                        if isinstance(rv, int) and not isinstance(rv, bool):
                            extracted_registers[rk_up] = rv
                            register_lines[rk_up] = rk_ln
                        elif isinstance(rv, str):
                            try:
                                extracted_registers[rk_up] = int(rv.strip(), 0)
                                register_lines[rk_up] = rk_ln
                            except ValueError:
                                pass
                if "RCC_CSR" in extracted_registers:
                    csr_val = extracted_registers["RCC_CSR"]
                    csr_ln = register_lines.get("RCC_CSR", 1)
                    for bit_mask, flag_name in _STM32_RCC_CSR_BITS:
                        if csr_val & bit_mask:
                            reset_causes.append({"cause": flag_name, "line": csr_ln, "source": "snapshot"})
                if "RCC_RSR" in extracted_registers:
                    rsr_val = extracted_registers["RCC_RSR"]
                    rsr_ln = register_lines.get("RCC_RSR", 1)
                    for bit_mask, flag_name in _STM32H7_RCC_RSR_BITS:
                        if rsr_val & bit_mask:
                            reset_causes.append({"cause": flag_name, "line": rsr_ln, "source": "snapshot_h7"})
                if isinstance(snap.get("reset_cause"), str) and snap["reset_cause"].strip():
                    reset_causes.append({
                        "cause": snap["reset_cause"].strip().upper(),
                        "line": _find_json_key_line(all_lines, "reset_cause"),
                        "source": "snapshot",
                    })
                json_line_count = 1
                scan_lines = []
        except json.JSONDecodeError:
            pass

    for line_no, raw_line in enumerate(scan_lines, 1):
        line_str = raw_line[:MAX_LINE_CHARS]
        line_str, n_red = redact_sensitive_text(line_str)
        redacted_count += n_red
        stripped = line_str.strip()
        if not stripped:
            continue

        # Attempt JSONL parsing first when line looks like a JSON object
        obj = None
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    obj = parsed
            except json.JSONDecodeError:
                obj = None

        if obj is not None:
            json_line_count += 1
            ev_type = str(obj.get("event") or obj.get("type") or "").strip().lower()
            inst = _norm_periph(obj.get("instance") or obj.get("peripheral"))
            _add_unique(build_ids, str(obj.get("gnu_build_id") or obj.get("build_id") or "").strip())
            _add_unique(run_ids, str(obj["run_id"]).strip() if obj.get("run_id") else None)
            t_info = {}
            for tk in ("t_us", "t_ms", "t_s"):
                v_t = obj.get(tk)
                if type(v_t) in (int, float) and -1e17 < v_t < 1e17:
                    t_info[tk] = v_t

            if ev_type in ("boot", "reset", "startup"):
                rec = {"line": line_no, "event": ev_type, **t_info}
                if "t_ms" in t_info:
                    boot_timestamps_ms.append(float(t_info["t_ms"]))
                elif "t_s" in t_info:
                    boot_timestamps_ms.append(float(t_info["t_s"]) * 1000.0)
                elif "t_us" in t_info:
                    boot_timestamps_ms.append(float(t_info["t_us"]) / 1000.0)
                if obj.get("reset_cause"):
                    rec["reset_cause"] = str(obj["reset_cause"])
                    reset_causes.append({"cause": str(obj["reset_cause"]), "line": line_no})
                boot_events.append(rec)

            if ev_type in ("clock_ready", "clock", "rcc") or obj.get("sysclk_hz"):
                for ck in ("sysclk_hz", "hclk_hz", "apb1_hz", "apb2_hz", "hse_hz"):
                    val = obj.get(ck)
                    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and val > 0:
                        clocks_reported.append({
                            "field": ck, "hz": int(round(val)), "line": line_no,
                            "source": "jsonl", **t_info,
                        })

            if ev_type in ("peripheral_init", "init", "i2c_transfer", "uart_config", "uart_rx", "error", "fault"):
                result_str = str(obj.get("result") or obj.get("status") or "").strip()
                if result_str in ("HAL_OK", "HAL_ERROR", "HAL_BUSY", "HAL_TIMEOUT"):
                    hal_status_counts[result_str] = hal_status_counts.get(result_str, 0) + 1
                if target_periph and inst and inst != target_periph and ev_type not in ("fault",):
                    continue
                rec = {
                    "line": line_no, "event": ev_type, "instance": inst,
                    "result": result_str or None, **t_info,
                }
                for extra_k in ("address_arg", "address_7bit", "baud", "message", "error_code", "rx_hex"):
                    if obj.get(extra_k) not in (None, ""):
                        rec[extra_k] = obj[extra_k]
                if len(peripheral_events) < MAX_EVENTS:
                    peripheral_events.append(rec)
                if ev_type == "i2c_transfer" or (inst and inst.startswith("I2C")):
                    i2c_events.append(rec)
                if ev_type in ("uart_config", "uart_rx") or (inst and ("UART" in inst)):
                    uart_events.append(rec)
                if ev_type in ("error", "fault") or result_str.upper() in ("NACK", "ERROR", "TIMEOUT", "HAL_ERROR", "HAL_TIMEOUT", "HAL_BUSY", "FAIL"):
                    if len(errors) < MAX_EVENTS:
                        errors.append(rec)
                if ev_type == "fault":
                    faults.append(rec)
            # Stage 3 JSONL events: RTOS, state machine, Flash/EEPROM, CAN/RS485/USB
            cur_run_id = str(obj["run_id"]).strip() if isinstance(obj.get("run_id"), str) and obj["run_id"].strip() else None
            if ev_type in ("boot", "reset", "startup"):
                state_history.append({"line": line_no, "state": "__BOOT_BOUNDARY__", "run_id": cur_run_id})
            if ev_type in ("rtos_stack_overflow", "rtos_wdt", "rtos_deadlock", "rtos_assert"):
                raw_task = obj.get("task")
                norm_task = raw_task.strip() if isinstance(raw_task, str) and raw_task.strip() else None
                raw_hwm = obj.get("high_water_mark")
                norm_hwm = raw_hwm if isinstance(raw_hwm, int) and not isinstance(raw_hwm, bool) else None
                rtos_events.append({
                    "line": line_no, "type": ev_type,
                    "task": norm_task, "high_water_mark": norm_hwm,
                    "detail": str(obj.get("message") or obj.get("detail") or "")[:160], **t_info,
                })
            if ev_type in ("state_transition", "state_wait", "state") or obj.get("state"):
                st_val = str(obj.get("state") or obj.get("to_state") or "").strip()
                if st_val:
                    state_history.append({
                        "line": line_no, "state": st_val,
                        "waiting_for": str(obj.get("waiting_for") or "").strip() or None,
                        "run_id": cur_run_id,
                        **t_info,
                    })
            if ev_type in ("flash_error", "eeprom_error"):
                flash_eeprom_errors.append({
                    "line": line_no, "type": ev_type,
                    "detail": str(obj.get("message") or obj.get("error") or obj.get("result") or "")[:160],
                    **t_info,
                })
            if ev_type in ("can_error", "rs485_error", "usb_error"):
                bus_errors.append({
                    "line": line_no, "bus": ev_type.split("_")[0].upper(),
                    "instance": inst, "detail": str(obj.get("message") or obj.get("error") or obj.get("result") or "")[:160],
                    **t_info,
                })
            continue

        # Free-text serial log scanning
        text_line_count += 1
        m_build = _BUILD_ID_RE.search(stripped)
        if m_build:
            _add_unique(build_ids, m_build.group(1))

        if _BOOT_RE.search(stripped):
            # Merge adjacent ESP32 banner lines (e.g., `ets ...` followed immediately by `rst:0x..`)
            is_esp_followup = (
                bool(boot_events)
                and (line_no - boot_events[-1].get("line", -10)) <= 2
                and bool(re.search(r"\brst:0x[0-9a-f]+", stripped, re.I))
                and bool(re.search(r"\bets\s+[A-Z][a-z]{2}", str(boot_events[-1].get("text") or ""), re.I))
            )
            if not is_esp_followup:
                ts_ms = None
                m_ts = _TS_PREFIX_RE.match(stripped)
                if m_ts:
                    raw_t = float(m_ts.group(1))
                    u_t = (m_ts.group(2) or "ms").lower()
                    ts_ms = raw_t * 1000.0 if u_t == "s" else (raw_t / 1000.0 if u_t in ("us", "µs", "μs") else raw_t)
                    boot_timestamps_ms.append(ts_ms)
                rec_b = {"line": line_no, "text": stripped[:180]}
                if ts_ms is not None:
                    rec_b["t_ms"] = round(ts_ms, 3)
                    if not m_ts.group(2):
                        rec_b["unit_assumed"] = True
                boot_events.append(rec_b)
                state_history.append({"line": line_no, "state": "__BOOT_BOUNDARY__"})

        m_esp_rst = _ESP32_RST_RE.search(stripped)
        if m_esp_rst:
            reset_causes.append({
                "cause": m_esp_rst.group(2).upper(),
                "code": m_esp_rst.group(1),
                "line": line_no,
                "text": stripped[:160],
            })

        for m_rst in _RESET_CAUSE_RE.finditer(stripped):
            # Respect explicit zero/false reset flag assignments (e.g. IWDGRSTF=0)
            flag_val = (m_rst.group(2) or "").strip().lower()
            if flag_val in ("0", "false"):
                continue
            cause_up = m_rst.group(1).upper()
            if not any(rc.get("line") == line_no and rc.get("cause") == cause_up for rc in reset_causes):
                reset_causes.append({"cause": cause_up, "line": line_no, "text": stripped[:160]})

        # Cortex-M / ESP32 crash registers & backtrace extraction
        for m_reg in _HEX_REG_RE.finditer(stripped):
            rk = (m_reg.group(1) or m_reg.group(3) or "").upper()
            raw_hex = m_reg.group(2) or m_reg.group(4) or ""
            if rk == "SCB_VTOR":
                rk = "VTOR"
            try:
                rv = int(raw_hex, 16)
            except ValueError:
                continue
            extracted_registers[rk] = rv
            register_lines[rk] = line_no
            if rk == "RCC_CSR":
                for bit_mask, flag_name in _STM32_RCC_CSR_BITS:
                    if rv & bit_mask and not any(rc.get("line") == line_no and rc.get("cause") == flag_name for rc in reset_causes):
                        reset_causes.append({"cause": flag_name, "line": line_no, "source": "RCC_CSR"})
            elif rk == "RCC_RSR":
                for bit_mask, flag_name in _STM32H7_RCC_RSR_BITS:
                    if rv & bit_mask and not any(rc.get("line") == line_no and rc.get("cause") == flag_name for rc in reset_causes):
                        reset_causes.append({"cause": flag_name, "line": line_no, "source": "RCC_RSR"})

        m_esp_panic = _ESP32_PANIC_RE.search(stripped)
        if m_esp_panic:
            p_rec = {
                "line": line_no,
                "core": int(m_esp_panic.group(1)),
                "reason": m_esp_panic.group(2).strip(),
                "text": stripped[:180],
            }
            esp32_panics.append(p_rec)
            faults.append({"line": line_no, "event": "esp32_panic", **p_rec})

        m_bt = _ESP32_BACKTRACE_RE.search(stripped)
        if m_bt:
            for pair in m_bt.group(1).split():
                pc_s, _, sp_s = pair.partition(":")
                try:
                    pc_v = int(pc_s, 16)
                    backtrace_addrs.append({"pc": pc_v, "pc_hex": f"0x{pc_v:08X}", "sp_hex": sp_s, "line": line_no})
                except ValueError:
                    pass

        for m_clk in _CLOCK_LOG_RE.finditer(stripped):
            name_k = m_clk.group(1).upper()
            val_hz = _to_hz(float(m_clk.group(2)), m_clk.group(3))
            if val_hz > 0:
                slot = "sysclk_hz" if "SYS" in name_k or name_k == "CLK" else (
                    "apb1_hz" if "APB1" in name_k or "PCLK1" in name_k else (
                        "apb2_hz" if "APB2" in name_k or "PCLK2" in name_k else "hclk_hz"
                    )
                )
                clocks_reported.append({"field": slot, "hz": val_hz, "line": line_no, "source": "text"})

        m_periph = _PERIPH_TOKEN_RE.search(stripped)
        line_periph = _norm_periph(m_periph.group(1)) if m_periph else None

        m_i2c_log = _I2C_ADDR_LOG_RE.search(stripped)
        if m_i2c_log:
            raw_addr = m_i2c_log.group(1).strip()
            try:
                addr_int = int(raw_addr, 16) if raw_addr.lower().startswith("0x") else int(raw_addr, 10)
            except ValueError:
                addr_int = None
            res_tok = m_i2c_log.group(2).upper()
            if addr_int is not None and (not target_periph or not line_periph or line_periph == target_periph):
                rec = {
                    "line": line_no, "event": "i2c_log", "instance": line_periph or "I2C1",
                    "address_arg": addr_int, "address_arg_hex": f"0x{addr_int:02X}",
                    "result": res_tok, "text": stripped[:180],
                }
                i2c_events.append(rec)
                if len(peripheral_events) < MAX_EVENTS:
                    peripheral_events.append(rec)
                if res_tok in ("NACK", "TIMEOUT", "ERROR") and len(errors) < MAX_EVENTS:
                    errors.append(rec)

        m_uart_log = _UART_BAUD_LOG_RE.search(stripped)
        if m_uart_log:
            u_inst = _norm_periph(m_uart_log.group(1))
            if not target_periph or u_inst == target_periph:
                uart_events.append({
                    "line": line_no, "event": "uart_log", "instance": u_inst,
                    "baud": int(m_uart_log.group(2)), "text": stripped[:180],
                })

        for m_hal in _HAL_STATUS_RE.finditer(stripped):
            st = m_hal.group(1)
            hal_status_counts[st] = hal_status_counts.get(st, 0) + 1
            if st != "HAL_OK" and (not target_periph or not line_periph or line_periph == target_periph):
                if len(errors) < MAX_EVENTS:
                    errors.append({
                        "line": line_no, "event": "hal_status", "instance": line_periph,
                        "result": st, "text": stripped[:180],
                    })

        m_assert = _ASSERT_RE.search(stripped)
        if m_assert:
            rec = {"line": line_no, "event": "assert", "detail": m_assert.group(1).strip(), "text": stripped[:180]}
            faults.append(rec)
            if len(errors) < MAX_EVENTS:
                errors.append(rec)

        m_fault = _FAULT_RE.search(stripped)
        if m_fault:
            rec = {"line": line_no, "event": "fault", "fault_type": m_fault.group(1), "text": stripped[:180]}
            faults.append(rec)
            if len(errors) < MAX_EVENTS:
                errors.append(rec)

        # Stage 3 free-text RTOS, state machine, Flash/EEPROM, CAN/RS485/USB patterns
        m_so = _RTOS_STACK_OVERFLOW_RE.search(stripped)
        if m_so:
            rtos_events.append({
                "line": line_no, "type": "rtos_stack_overflow",
                "task": (m_so.group(1) or "").strip() or None, "text": stripped[:180],
            })
        m_hwm = _RTOS_HWM_RE.search(stripped)
        if m_hwm:
            hwm_v = int(m_hwm.group(2))
            if hwm_v <= 16:
                rtos_events.append({
                    "line": line_no, "type": "rtos_low_stack_hwm",
                    "task": (m_hwm.group(1) or "").strip() or None,
                    "high_water_mark": hwm_v, "text": stripped[:180],
                })
        m_twdt = _RTOS_TASK_WDT_RE.search(stripped)
        if m_twdt:
            rtos_events.append({
                "line": line_no, "type": "rtos_wdt",
                "task": (m_twdt.group(1) or "").strip()[:80] or None, "text": stripped[:180],
            })
        if _RTOS_ISR_PRIO_ASSERT_RE.search(stripped):
            rtos_events.append({"line": line_no, "type": "rtos_isr_priority_assert", "text": stripped[:180]})
        m_dl = _RTOS_DEADLOCK_RE.search(stripped)
        if m_dl:
            rtos_events.append({"line": line_no, "type": "rtos_deadlock", "detail": m_dl.group(1), "text": stripped[:180]})

        m_st = _STATE_TEXT_RE.search(stripped)
        if m_st:
            state_history.append({
                "line": line_no, "state": m_st.group(1),
                "waiting_for": m_st.group(2) if m_st.group(2) else None,
            })

        m_fl = _FLASH_ERR_RE.search(stripped)
        if m_fl:
            fl_det = next((g for g in m_fl.groups() if g), m_fl.group(0))
            fl_kind = "eeprom_error" if re.search(r"eeprom", stripped, re.I) else "flash_error"
            flash_eeprom_errors.append({"line": line_no, "type": fl_kind, "detail": fl_det, "text": stripped[:180]})

        m_can = _CAN_ERR_RE.search(stripped)
        if m_can:
            bus_errors.append({"line": line_no, "bus": "CAN", "instance": line_periph or "CAN1", "detail": m_can.group(1)[:120], "text": stripped[:180]})
        m_usb = _USB_ERR_RE.search(stripped)
        if m_usb:
            bus_errors.append({"line": line_no, "bus": "USB", "instance": "USB", "detail": m_usb.group(1)[:120], "text": stripped[:180]})
        m_485 = _RS485_ERR_RE.search(stripped)
        if m_485:
            bus_errors.append({"line": line_no, "bus": "RS485", "instance": line_periph or "RS485", "detail": m_485.group(1)[:120], "text": stripped[:180]})

    if is_snapshot_ext and json_line_count > 0:
        fmt = "register_snapshot"
    elif json_line_count > 0 and text_line_count == 0:
        fmt = "jsonl"
    elif json_line_count > 0 and text_line_count > 0:
        fmt = "mixed"
    elif is_jsonl_ext and json_line_count == 0:
        fmt = "jsonl_invalid"
    else:
        fmt = "text"

    # Decode Cortex-M HardFault & RISC-V (ESP32-C3/C6) panic registers
    cortex_m_fault = decode_cortex_m_fault(extracted_registers)
    riscv_fault = decode_riscv_fault(extracted_registers)
    resolved_symbols: list[dict] = []
    architecture = "RISC-V" if riscv_fault else "Arm" if cortex_m_fault else None
    selected, build_verified, symbol_notes = _select_images(symbol_maps or {}, build_ids, architecture)
    if selected:
        addrs_to_resolve: list[tuple[str, int]] = []
        if cortex_m_fault:
            if "pc" in cortex_m_fault:
                addrs_to_resolve.append(("PC", cortex_m_fault["pc"]))
            if "lr" in cortex_m_fault and (cortex_m_fault["lr"] & 0xFFFFFF00) != 0xFFFFFF00:
                addrs_to_resolve.append(("LR", cortex_m_fault["lr"]))
        elif "PC" in extracted_registers:
            addrs_to_resolve.append(("PC", extracted_registers["PC"]))
        if riscv_fault:
            if "mepc" in riscv_fault:
                addrs_to_resolve.append(("MEPC", riscv_fault["mepc"]))
            if "ra" in riscv_fault:
                addrs_to_resolve.append(("RA", riscv_fault["ra"]))
        for idx_bt, bt in enumerate(backtrace_addrs[:8]):
            addrs_to_resolve.append((f"BT[{idx_bt}]", bt["pc"]))
        for role, addr_val in addrs_to_resolve:
            hit = resolve_address_in_maps(addr_val, selected)
            if hit:
                resolved_symbols.append({"role": role, "address": f"0x{addr_val:08X}",
                                         "build_id_match": build_verified, **hit})
            elif role in ("PC", "MEPC"):
                symbol_notes.append(f"{role} 0x{addr_val:08X} 未命中唯一的函数区间，未推测行号。")
        if cortex_m_fault and resolved_symbols:
            cortex_m_fault["resolved_symbols"] = resolved_symbols
        if riscv_fault and resolved_symbols:
            riscv_fault["resolved_symbols"] = resolved_symbols

    # Compute periodic reboot interval statistics from boot timestamps
    boot_intervals_ms: list[float] = []
    if len(boot_timestamps_ms) >= 2:
        for a, b in zip(boot_timestamps_ms, boot_timestamps_ms[1:]):
            if b > a:
                boot_intervals_ms.append(round(b - a, 2))
    boot_period_ms = round(statistics.median(boot_intervals_ms), 2) if boot_intervals_ms else None
    is_periodic_reboot = False
    if len(boot_intervals_ms) >= 2 and boot_period_ms and boot_period_ms > 0:
        max_dev = max(abs(iv - boot_period_ms) / boot_period_ms for iv in boot_intervals_ms)
        is_periodic_reboot = max_dev <= 0.12

    esp32_fault = None
    if esp32_panics or riscv_fault:
        esp32_fault = {
            "architecture": "esp32_riscv" if riscv_fault else "esp32",
            "panics": esp32_panics[:10],
            "excvaddr": f"0x{extracted_registers['EXCVADDR']:08X}" if "EXCVADDR" in extracted_registers else None,
            "pc_hex": f"0x{extracted_registers['PC']:08X}" if "PC" in extracted_registers else (riscv_fault.get("mepc_hex") if riscv_fault else None),
            "backtrace": backtrace_addrs[:12],
            "riscv_fault": riscv_fault,
            "resolved_symbols": resolved_symbols,
        }

    # Check FLASH_SR register non-zero error flags (0xD4 excludes bit 5 EOP=0x20 normal completion on F1!)
    if "FLASH_SR" in extracted_registers:
        fsr = extracted_registers["FLASH_SR"]
        if fsr & 0xD4:
            flash_eeprom_errors.append({
                "line": register_lines.get("FLASH_SR", 1),
                "type": "flash_sr_error",
                "detail": f"FLASH_SR=0x{fsr:08X}",
            })

    # Decode CAN_ESR error status register (BOFF=bit2, EPVF=bit1, EWGF=bit0, TEC=bits16..23, REC=bits24..31)
    can_esr_decoded = None
    if "CAN_ESR" in extracted_registers:
        esr = extracted_registers["CAN_ESR"]
        esr_flags = []
        if esr & 0x04:
            esr_flags.append("BOFF(Bus-Off)")
        if esr & 0x02:
            esr_flags.append("EPVF(Error-Passive)")
        if esr & 0x01:
            esr_flags.append("EWGF(Error-Warning)")
        tec = (esr >> 16) & 0xFF
        rec = (esr >> 24) & 0xFF
        can_esr_decoded = {
            "raw_hex": f"0x{esr:08X}", "flags": esr_flags, "tec": tec, "rec": rec,
            "line": register_lines.get("CAN_ESR", 1),
        }
        if esr_flags or tec >= 96 or rec >= 96:
            bus_errors.append({
                "line": register_lines.get("CAN_ESR", 1),
                "bus": "CAN", "instance": "CAN1",
                "detail": f"CAN_ESR=0x{esr:08X} ({','.join(esr_flags) or 'ERR'}, TEC={tec}, REC={rec})",
            })

    # Detect state-machine stall within the SAME run_id & without intervening boot boundaries
    state_machine_stall = None
    if len(state_history) >= 3:
        tail_entry = state_history[-1]
        tail_st = tail_entry["state"]
        tail_run = tail_entry.get("run_id")
        if tail_st != "__BOOT_BOUNDARY__" and tail_st.upper() not in ("IDLE", "OK", "DONE", "READY", "RUNNING"):
            streak = 0
            first_ln = tail_entry["line"]
            wait_for = tail_entry.get("waiting_for")
            for entry in reversed(state_history):
                if entry["state"] == "__BOOT_BOUNDARY__":
                    break
                if tail_run is not None and entry.get("run_id") is not None and entry["run_id"] != tail_run:
                    break
                if entry["state"] == tail_st:
                    streak += 1
                    first_ln = entry["line"]
                    if not wait_for and entry.get("waiting_for"):
                        wait_for = entry["waiting_for"]
                else:
                    break
            if streak >= 3:
                state_machine_stall = {
                    "state": tail_st,
                    "waiting_for": wait_for,
                    "repeat_count": streak,
                    "first_line": first_ln,
                    "last_line": tail_entry["line"],
                    "run_id": tail_run,
                    "truncated": truncated,
                }

    # Extract map vector table addresses if symbol maps were supplied
    map_vector_tables = [
        {
            "map_evidence_id": mid,
            "map_file": mdata.get("file"),
            "vector_table_addr": mdata["vector_table_addr"],
            "vector_table_addr_hex": mdata["vector_table_addr_hex"],
        }
        for mid, mdata in selected.items()
        if mdata.get("vector_table_addr") is not None
    ]

    return {
        "evidence_id": evidence_id,
        "file": file_name,
        "sha256": sha256 or hashlib.sha256(raw).hexdigest(),
        "format": fmt,
        "task": task,
        "symbol_maps_loaded": list(symbol_maps or {}),
        "symbol_notes": symbol_notes[:12],
        "selected_maps": list(selected),
        "build_id_match": build_verified,
        "peripheral_filter": target_periph,
        "total_lines": total_lines,
        "scanned_lines": len(scan_lines),
        "truncated": truncated,
        "redacted_secrets": redacted_count,
        "boot_count": len(boot_events),
        "boot_events": boot_events[:20],
        "boot_intervals_ms": boot_intervals_ms[:16],
        "boot_period_ms": boot_period_ms,
        "is_periodic_reboot": is_periodic_reboot,
        "build_ids": build_ids[:10],
        "run_ids": run_ids[:10],
        "reset_causes": reset_causes[:20],
        "clocks_reported": clocks_reported[:20],
        "hal_status_counts": hal_status_counts,
        "peripheral_events": peripheral_events[:40],
        "i2c_events": i2c_events[:20],
        "uart_events": uart_events[:20],
        "errors": errors[:30],
        "faults": faults[:20],
        "cortex_m_fault": cortex_m_fault,
        "esp32_fault": esp32_fault,
        "resolved_symbols": resolved_symbols,
        "register_lines": register_lines,
        "vtor": extracted_registers.get("VTOR"),
        "vtor_hex": f"0x{extracted_registers['VTOR']:08X}" if "VTOR" in extracted_registers else None,
        "map_vector_tables": map_vector_tables,
        "rtos_events": rtos_events[:30],
        "state_machine_stall": state_machine_stall,
        "flash_eeprom_errors": flash_eeprom_errors[:20],
        "bus_errors": bus_errors[:30],
        "can_esr": can_esr_decoded,
        "note": (
            "运行日志、崩溃转储与符号反查仅反映程序已记录的执行事实，不能单独作为硬件或软件根因的 confirmed 依据；"
            + ("日志已截断，禁止据此断言某初始化或事件从未发生。" if truncated else "扫描完整。")
        ),
    }
