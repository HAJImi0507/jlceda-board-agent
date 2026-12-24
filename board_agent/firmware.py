"""Read-only deterministic firmware configuration extractor (STM32 HAL & .ioc).

Pure Python standard library.  Never executes user code, macros, compilers, or
external processes.  Every extracted configuration item carries an exact source
anchor (``evidence_id``, ``file``, ``function``, ``line_start``, ``line_end``)
and an explicit ``resolution`` status (``literal``, ``resolved``, ``conditional``,
``ambiguous``, or ``unresolved``).
"""
from __future__ import annotations

import hashlib
import re

from .runtime import redact_sensitive_text

PIN_TOKEN = re.compile(r"\b(P[A-G]\d{1,2}|GPIO_NUM_\d{1,2})\b")
FUNCTION_TOKENS = (
    "TX", "RX", "SCL", "SDA", "SCK", "MOSI", "MISO", "NSS", "PWM",
    "TIM", "ADC", "DAC", "EXTI", "WKUP", "MCO", "NRST", "BOOT",
    "SWDIO", "SWCLK", "CAN", "USB",
)

_C_COMMENT_OR_STRING = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|/\*.*?\*/|//[^\n]*',
    re.S,
)
_LPUART_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?lpuart)(\d+)(?![0-9])", re.I)
_UART_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:usart|uart|huart)(\d+)(?![0-9])", re.I)
_I2C_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?i2c|iic)(\d+)(?![0-9])", re.I)
_SPI_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?spi)(\d+)(?![0-9])", re.I)
_TIM_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?tim)(\d+)(?![0-9])", re.I)

_DEFINE_RE = re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)\s+([^\n]+?)\s*$", re.M)
_FUNC_DEF_RE = re.compile(
    r"^[ \t]*(?:static\s+)?(?:inline\s+)?(?:const\s+)?(?:unsigned\s+|signed\s+)?"
    r"[A-Za-z_]\w*(?:\s*\*+)?\s+([A-Za-z_]\w*)\s*\([^;{}]*\)\s*\{",
    re.M,
)
_INT_LITERAL_RE = re.compile(r"^(?:0[xX][0-9a-fA-F]+|0[bB][01]+|\d+)[uUlL]*$")
_SHIFT_EXPR_RE = re.compile(
    r"^\(?\s*(0[xX][0-9a-fA-F]+|\d+|[A-Za-z_]\w*)\s*(<<|>>)\s*(\d+)\s*\)?$"
)
_HAL_I2C_CALL_RE = re.compile(
    r"\b(HAL_I2C_(?:Master_Transmit|Master_Receive|Mem_Write|Mem_Read|IsDeviceReady"
    r"|Master_Transmit_IT|Master_Receive_IT|Master_Transmit_DMA|Master_Receive_DMA))\s*\("
    r"\s*&?\s*([A-Za-z_]\w*)\s*,\s*([^,\n]+)",
)
_SEVEN_BIT_I2C_CALL_RE = re.compile(
    r"\b(Wire\d*\.beginTransmission|i2c_master_write_to_device|i2c_master_read_from_device"
    r"|i2c_write_blocking|i2c_read_blocking)\s*\(([^)\n]+)\)",
)
_RCC_CLK_ENABLE_RE = re.compile(r"__HAL_RCC_([A-Z0-9_]+)_CLK_ENABLE\s*\(\s*\)")
_SPI_FIELD_RE = re.compile(
    r"([A-Za-z_]\w*)\.Init\.(Mode|Direction|DataSize|CLKPolarity|CLKPhase|NSS|BaudRatePrescaler|FirstBit)\s*=\s*([A-Za-z0-9_]+)\s*;",
)
_HAL_SPI_ASYNC_CALL_RE = re.compile(
    r"\b(HAL_SPI_(?:Transmit|Receive|TransmitReceive)_(?:DMA|IT))\s*\(\s*&?\s*([A-Za-z_]\w*)",
)
_GPIO_CS_HIGH_RE = re.compile(
    r"\bHAL_GPIO_WritePin\s*\(\s*([^,\n]+?)\s*,\s*([^,\n]+?)\s*,\s*(GPIO_PIN_SET|1)\s*\)",
)
_NVIC_ENABLE_RE = re.compile(r"\bHAL_NVIC_EnableIRQ\s*\(\s*([A-Za-z0-9_]+)\s*\)")
_NVIC_PRIO_RE = re.compile(
    r"\bHAL_NVIC_SetPriority\s*\(\s*([A-Za-z0-9_]+)\s*,\s*([^,\n]+?)\s*,\s*([^)\n]+?)\s*\)"
)
_IT_ENABLE_CALL_RE = re.compile(
    r"\b(HAL_(?:UART|I2C|SPI|TIM|ADC|CAN)_[A-Za-z0-9_]*_IT|__HAL_(?:UART|I2C|SPI|TIM)_ENABLE_IT)\s*\(\s*&?\s*([A-Za-z_]\w*)",
)
_DMA_FIELD_RE = re.compile(
    r"([A-Za-z_]\w*(?:dma[A-Za-z0-9_]*))\.(?:Instance|Init\.(Direction|Request|Channel|Mode|PeriphInc|MemInc))\s*=\s*([A-Za-z0-9_]+)\s*;",
    re.I,
)
_DMA_LINK_RE = re.compile(
    r"__HAL_LINKDMA\s*\(\s*&?\s*([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)\s*,\s*([A-Za-z_]\w*)\s*\)"
)
_CCMRAM_DECL_RE = re.compile(
    r"__attribute__\s*\(\s*\(\s*section\s*\(\s*\"([^\"]*(?:ccmram|dtcm|itcm)[^\"]*)\"\s*\)\s*\)\s*\)\s*[^;]*?\b([A-Za-z_]\w*)\s*(?:\[|\s*=|\s*;)",
    re.I,
)
_HAL_DMA_CALL_RE = re.compile(
    r"\b(HAL_(?:UART|SPI|I2C|ADC|DAC|TIM)_[A-Za-z0-9_]*_DMA)\s*\(\s*&?\s*([A-Za-z_]\w*)\s*,\s*(?:\([^)]+\)\s*)?&?\s*([A-Za-z_]\w*)",
)
_IWDG_FIELD_RE = re.compile(
    r"([A-Za-z_]\w*)\.Init\.(Prescaler|Reload|Window)\s*=\s*([^;\n]+);"
)
_WDT_REFRESH_RE = re.compile(r"\b(HAL_IWDG_Refresh|HAL_WWDG_Refresh|esp_task_wdt_reset)\s*\(")
_PWR_SLEEP_RE = re.compile(
    r"\b(HAL_PWR_Enter(?:SLEEP|STOP|STANDBY)Mode|HAL_PWR_EnableWakeUpPin|HAL_PWREx_EnterSTOP\dMode)\s*\("
)

MAX_FIRMWARE_BYTES = 2 * 1024 * 1024


def decode_text(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def strip_comments_preserve_lines(text: str) -> str:
    """Strip C/C++ comments while preserving exact line numbers and string literals."""
    def _replace(match: re.Match) -> str:
        token = match.group(0)
        if token.startswith(('"', "'")):
            return token
        if token.startswith("/*"):
            newlines = token.count("\n")
            return "\n" * newlines if newlines else " "
        return ""
    return _C_COMMENT_OR_STRING.sub(_replace, text)


def strip_comments_and_strings_preserve_lines(text: str) -> str:
    """Strip C/C++ comments AND blank string literal bodies while preserving exact line numbers."""
    def _replace(match: re.Match) -> str:
        token = match.group(0)
        if token.startswith(('"', "'")):
            quote = token[0]
            newlines = token.count("\n")
            return quote + ("\n" * newlines) + quote
        if token.startswith("/*"):
            newlines = token.count("\n")
            return "\n" * newlines if newlines else " "
        return ""
    return _C_COMMENT_OR_STRING.sub(_replace, text)


def uart_instance_key(text: str | None) -> tuple[str, int] | None:
    raw = str(text or "")
    m_lp = _LPUART_INST_RE.search(raw)
    if m_lp:
        return ("lpuart", int(m_lp.group(1)))
    m_u = _UART_INST_RE.search(raw)
    if m_u:
        return ("uart", int(m_u.group(1)))
    return None


def uart_instance_label(text: str | None) -> str | None:
    key = uart_instance_key(text)
    if key is None:
        return None
    kind, num = key
    return f"LPUART{num}" if kind == "lpuart" else f"USART{num}"


def i2c_instance_label(text: str | None) -> str | None:
    m = _I2C_INST_RE.search(str(text or ""))
    return f"I2C{int(m.group(1))}" if m else None


def spi_instance_label(text: str | None) -> str | None:
    m = _SPI_INST_RE.search(str(text or ""))
    return f"SPI{int(m.group(1))}" if m else None


def tim_instance_label(text: str | None) -> str | None:
    m = _TIM_INST_RE.search(str(text or ""))
    return f"TIM{int(m.group(1))}" if m else None


def peripheral_instance_label(text: str | None) -> str | None:
    for fn in (uart_instance_label, i2c_instance_label, spi_instance_label, tim_instance_label):
        res = fn(text)
        if res:
            return res
    return None


def _function_tokens(text: str) -> set[str]:
    upper = (text or "").upper()
    return {token for token in FUNCTION_TOKENS if token in upper}


def _line_of_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


def _find_function_spans(code: str) -> list[dict]:
    """Locate C function definitions with 1-based start/end line spans."""
    spans: list[dict] = []
    n = len(code)
    for m in _FUNC_DEF_RE.finditer(code):
        name = m.group(1)
        if name in ("if", "for", "while", "switch", "else", "do"):
            continue
        brace_pos = m.end() - 1
        depth = 0
        pos = brace_pos
        in_str = None
        escaped = False
        while pos < n:
            ch = code[pos]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == in_str:
                    in_str = None
            else:
                if ch in ('"', "'"):
                    in_str = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        spans.append({
                            "name": name,
                            "line_start": _line_of_offset(code, m.start()),
                            "line_end": _line_of_offset(code, pos),
                        })
                        break
            pos += 1
    return spans


def _enclosing_function(spans: list[dict], line_no: int) -> str | None:
    for sp in spans:
        if sp["line_start"] <= line_no <= sp["line_end"]:
            return sp["name"]
    return None


def _conditional_lines(code: str) -> tuple[set[int], set[int]]:
    """Track 1-based lines inside ``#if/#ifdef/#ifndef`` and explicitly disabled ``#if 0`` blocks."""
    cond: set[int] = set()
    disabled: set[int] = set()
    stack: list[bool] = []
    for idx, line in enumerate(code.splitlines(), 1):
        stripped = line.lstrip()
        m_if = re.match(r"#\s*if(def|ndef)?\b(.*)$", stripped)
        if m_if:
            kind_suffix = m_if.group(1) or ""
            expr = m_if.group(2).strip()
            is_zero = (not kind_suffix) and bool(re.fullmatch(r"\(?\s*0\s*\)?", expr))
            stack.append(is_zero)
        elif re.match(r"#\s*else\b", stripped):
            if stack:
                stack[-1] = not stack[-1]
        elif re.match(r"#\s*elif\b(.*)$", stripped):
            if stack:
                m_el = re.match(r"#\s*elif\b(.*)$", stripped)
                expr = (m_el.group(1) if m_el else "").strip()
                stack[-1] = bool(re.fullmatch(r"\(?\s*0\s*\)?", expr))
        elif re.match(r"#\s*endif\b", stripped):
            if stack:
                stack.pop()
        elif stack:
            if any(stack):
                disabled.add(idx)
            else:
                cond.add(idx)
    return cond, disabled


def _parse_int_literal(token: str) -> int | None:
    s = token.strip()
    while s.startswith("(") and s.endswith(")"):
        inner = s[1:-1].strip()
        if inner.count("(") != inner.count(")"):
            break
        s = inner
    if not _INT_LITERAL_RE.fullmatch(s):
        return None
    cleaned = s.rstrip("uUlL")
    try:
        return int(cleaned, 0)
    except ValueError:
        return None


_C_CAST_PREFIX_RE = re.compile(
    r"^\(\s*(?:const\s+|volatile\s+)*(?:unsigned\s+|signed\s+)?"
    r"(?:u?int(?:8|16|32|64)_t|size_t|uintptr_t|char|short|int|long(?:\s+long)?|float|double)\s*\*?\s*\)\s*"
)


def _resolve_int_expr(expr: str, define_map: dict[str, list[str]], depth: int = 0) -> tuple[int | None, str]:
    """Deterministically resolve simple integer literals, macros, and bit shifts."""
    if depth > 4:
        return None, "unresolved"
    raw = expr.strip()
    # Strip explicit C scalar type casts (e.g. (uint16_t)0x50), never parenthesized macros like (EEPROM_ADDR).
    raw = _C_CAST_PREFIX_RE.sub("", raw)
    lit = _parse_int_literal(raw)
    if lit is not None:
        return lit, "literal"
    m_shift = _SHIFT_EXPR_RE.fullmatch(raw)
    if m_shift:
        lhs_val, lhs_res = _resolve_int_expr(m_shift.group(1), define_map, depth + 1)
        shift_amt = int(m_shift.group(3))
        if lhs_val is not None and 0 <= shift_amt <= 31:
            val = (lhs_val << shift_amt) if m_shift.group(2) == "<<" else (lhs_val >> shift_amt)
            return val, ("literal" if lhs_res == "literal" else "resolved")
        return None, "unresolved"
    ident = raw.strip("() ")
    if re.fullmatch(r"[A-Za-z_]\w*", ident) and ident in define_map:
        vals = define_map[ident]
        if len(vals) > 1:
            return None, "ambiguous"
        v, r = _resolve_int_expr(vals[0], define_map, depth + 1)
        if v is not None:
            return v, "resolved"
        return None, r
    return None, "unresolved"


def _source_anchor(evidence_id: str, file_name: str, line_start: int,
                   line_end: int | None = None, function: str | None = None) -> dict:
    anchor = {
        "evidence_id": evidence_id,
        "file": file_name,
        "line_start": int(line_start),
        "line_end": int(line_end if line_end is not None else line_start),
    }
    if function:
        anchor["function"] = function
    return anchor


def parse_firmware(evidence_id: str, file_name: str, raw: bytes,
                   sha256: str | None = None, ir=None) -> dict:
    """Parse ``.ioc`` / STM32 HAL ``.c/.h/.cpp/.hpp`` into structured firmware facts."""
    truncated = len(raw) > MAX_FIRMWARE_BYTES
    effective_raw = raw[:MAX_FIRMWARE_BYTES] if truncated else raw
    text = decode_text(effective_raw)
    lines = text.splitlines()
    total_lines = len(lines)
    code = strip_comments_preserve_lines(text)
    scan_code = strip_comments_and_strings_preserve_lines(text)

    pins: dict[str, dict] = {}
    baud: list[dict] = []
    macros: dict[str, str] = {}
    clocks: dict[str, str] = {}
    uarts: dict[str, dict] = {}
    i2c_configs: dict[str, dict] = {}
    i2c_calls: list[dict] = []
    spi_configs: dict[str, dict] = {}
    spi_cs_hazards: list[dict] = []
    nvic_enabled: list[dict] = []
    nvic_priorities: list[dict] = []
    it_enables: list[dict] = []
    irq_handlers: list[dict] = []
    irq_hazards: list[dict] = []
    dma_configs: dict[str, dict] = {}
    dma_links: list[dict] = []
    dma_hazards: list[dict] = []
    watchdog_config: dict = {"refresh_calls": []}
    sleep_calls: list[dict] = []
    clock_params: dict[str, dict] = {}
    rcc_enabled: list[dict] = []
    init_calls: list[dict] = []
    gpio_details: list[dict] = []
    functions: list[dict] = []

    is_ioc = file_name.lower().endswith(".ioc")
    if is_ioc:
        for line_no, line in enumerate(lines, 1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, value = stripped.partition("=")
            key, value = key.strip(), value.strip()
            macros[key] = value
            src = _source_anchor(evidence_id, file_name, line_no)

            if "BaudRate" in key:
                try:
                    b_val = int(value)
                except ValueError:
                    b_val = None
                if b_val is not None:
                    inst = uart_instance_label(key)
                    b_entry = {"key": key, "baud": b_val, "source": src, "resolution": "literal"}
                    if inst:
                        b_entry["instance"] = inst
                        uarts.setdefault(inst, {"instance": inst}).update({
                            "baud": b_val, "baud_source": src, "resolution": "literal",
                        })
                    baud.append(b_entry)

            m_uart_field = re.match(r"^((?:LP)?USART?\d+)\.(WordLength|StopBits|Parity)$", key, re.I)
            if m_uart_field:
                inst = uart_instance_label(m_uart_field.group(1)) or m_uart_field.group(1).upper()
                uarts.setdefault(inst, {"instance": inst})[m_uart_field.group(2).lower()] = {
                    "value": value, "source": src, "resolution": "literal",
                }

            m_i2c_field = re.match(r"^(I2C\d+)\.(ClockSpeed|Timing|AddressingMode|OwnAddress1)$", key, re.I)
            if m_i2c_field:
                inst = m_i2c_field.group(1).upper()
                i2c_configs.setdefault(inst, {"instance": inst})[m_i2c_field.group(2)] = {
                    "value": value, "source": src, "resolution": "literal",
                }

            m_spi_field = re.match(r"^(SPI\d+)\.(CLKPolarity|CLKPhase|Mode|Direction|DataSize|NSS|BaudRatePrescaler)$", key, re.I)
            if m_spi_field:
                inst = m_spi_field.group(1).upper()
                spi_configs.setdefault(inst, {"instance": inst})[m_spi_field.group(2)] = {
                    "value": value, "source": src, "resolution": "literal",
                }

            m_nvic_ioc = re.match(r"^NVIC\.([A-Za-z0-9_]+IRQn)=true\b", stripped)
            if m_nvic_ioc:
                nvic_enabled.append({"irq": m_nvic_ioc.group(1), "source": src})

            if key.startswith("RCC.") and any(
                t in key for t in ("HSE", "HSI", "LSE", "SYSCLK", "APB", "PLL", "HCLK")
            ):
                clocks[key] = value
                try:
                    num_v = int(float(value))
                except ValueError:
                    num_v = None
                if key == "RCC.HSE_VALUE" and num_v:
                    clock_params["hse_hz"] = {"value": num_v, "source": src, "resolution": "literal"}
                elif key == "RCC.SYSCLKFreq_VALUE" and num_v:
                    clock_params["sysclk_hz"] = {"value": num_v, "source": src, "resolution": "literal"}
                elif key == "RCC.APB1Freq_Value" and num_v:
                    clock_params["apb1_hz"] = {"value": num_v, "source": src, "resolution": "literal"}
                elif key == "RCC.APB2Freq_Value" and num_v:
                    clock_params["apb2_hz"] = {"value": num_v, "source": src, "resolution": "literal"}
                elif key == "RCC.SYSCLKSource":
                    clock_params["sysclk_source"] = {"value": value, "source": src, "resolution": "literal"}

            m_pin = re.match(r"^(P[A-G]\d{1,2})\.(Mode|Signal|GPIO_Label|GPIO_ModeDefaultOutputPP|GPIO_PuPd)$", key)
            if m_pin:
                pin_name = m_pin.group(1)
                field_name = m_pin.group(2)
                pins.setdefault(pin_name, {})[field_name] = value
                pins[pin_name].setdefault("_sources", {})[field_name] = src
    else:
        functions = _find_function_spans(scan_code)
        cond_lines, disabled_lines = _conditional_lines(scan_code)
        define_map: dict[str, list[str]] = {}
        _SECRET_MACRO_RE = re.compile(
            r"(?i)(?:password|passwd|pwd|psk|wifi_?pass|secret|api_?key|token|private_?key)"
        )
        for m in _DEFINE_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            if line_no in disabled_lines:
                continue
            name, val = m.group(1), m.group(2).strip()
            define_map.setdefault(name, []).append(val)
            if _SECRET_MACRO_RE.search(name):
                macros[name] = "***"
            else:
                red_val, _ = redact_sensitive_text(val)
                macros[name] = red_val
            src = _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no))
            res_tag = "conditional" if line_no in cond_lines else "literal"
            if re.search(r"Baud|BAUD", name):
                int_v, r_stat = _resolve_int_expr(val, define_map)
                if int_v is not None:
                    inst = uart_instance_label(name)
                    b_entry = {
                        "key": name, "baud": int_v, "source": src,
                        "resolution": "conditional" if line_no in cond_lines else r_stat,
                    }
                    if inst:
                        b_entry["instance"] = inst
                        uarts.setdefault(inst, {"instance": inst}).update({
                            "baud": int_v, "baud_source": src, "resolution": b_entry["resolution"],
                        })
                    baud.append(b_entry)
            if name in ("HSE_VALUE", "HSI_VALUE", "SYSCLK_FREQ", "SYSTEM_CORE_CLOCK"):
                int_v, r_stat = _resolve_int_expr(val, define_map)
                if int_v is not None:
                    clocks[name] = str(int_v)
                    slot = "hse_hz" if name == "HSE_VALUE" else ("hsi_hz" if name == "HSI_VALUE" else "sysclk_hz")
                    clock_params[slot] = {
                        "value": int_v, "source": src,
                        "resolution": "conditional" if line_no in cond_lines else r_stat,
                    }

        # UART / I2C / RCC assignments in HAL C code (scan_code blanks string literals)
        for m in re.finditer(
            r"((?:[A-Za-z_]\w*(?:\.|->))*\w*(?:BaudRate|Baud)\w*)\s*=\s*([^;\n]+);",
            scan_code,
        ):
            lhs, rhs = m.group(1).strip(), m.group(2).strip()
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            fn_name = _enclosing_function(functions, line_no)
            src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
            int_v, r_stat = _resolve_int_expr(rhs, define_map)
            if line_no in cond_lines and r_stat in ("literal", "resolved"):
                r_stat = "conditional"
            macros[lhs] = redact_sensitive_text(rhs)[0]
            if int_v is not None:
                inst = uart_instance_label(lhs) or uart_instance_label(fn_name)
                b_entry = {"key": lhs, "baud": int_v, "source": src, "resolution": r_stat}
                if inst:
                    b_entry["instance"] = inst
                    uarts.setdefault(inst, {"instance": inst}).update({
                        "baud": int_v, "baud_source": src, "resolution": r_stat,
                    })
                baud.append(b_entry)

        # UART frame parameters (WordLength, StopBits, Parity)
        for m in re.finditer(
            r"([A-Za-z_]\w*)\.Init\.(WordLength|StopBits|Parity)\s*=\s*([A-Za-z0-9_]+)\s*;",
            scan_code,
        ):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            fn_name = _enclosing_function(functions, line_no)
            inst = uart_instance_label(m.group(1)) or uart_instance_label(fn_name)
            if inst:
                uarts.setdefault(inst, {"instance": inst})[m.group(2).lower()] = {
                    "value": m.group(3),
                    "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
                    "resolution": "conditional" if line_no in cond_lines else "literal",
                }

        # I2C Init configs (ClockSpeed / Timing / AddressingMode)
        for m in re.finditer(
            r"([A-Za-z_]\w*)\.Init\.(ClockSpeed|Timing|AddressingMode|OwnAddress1)\s*=\s*([^;\n]+);",
            scan_code,
        ):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            fn_name = _enclosing_function(functions, line_no)
            inst = i2c_instance_label(m.group(1)) or i2c_instance_label(fn_name)
            if inst:
                rhs = m.group(3).strip()
                int_v, r_stat = _resolve_int_expr(rhs, define_map)
                i2c_configs.setdefault(inst, {"instance": inst})[m.group(2)] = {
                    "value": int_v if int_v is not None else rhs,
                    "raw": rhs,
                    "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
                    "resolution": "conditional" if line_no in cond_lines else r_stat,
                }

        # STM32 HAL I2C calls (HAL expects 8-bit left-shifted DevAddress: addr_7bit << 1)
        for m in _HAL_I2C_CALL_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            api, handle, addr_expr = m.group(1), m.group(2), m.group(3).strip()
            fn_name = _enclosing_function(functions, line_no)
            src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
            inst = i2c_instance_label(handle) or i2c_instance_label(fn_name)
            has_shift = "<<" in addr_expr
            raw_val, r_stat = _resolve_int_expr(addr_expr, define_map)
            if not has_shift and re.fullmatch(r"[A-Za-z_]\w*", addr_expr.strip("() ")):
                defs = define_map.get(addr_expr.strip("() "), ())
                if any("<<" in d for d in defs):
                    has_shift = True
            wire_7bit = (raw_val >> 1) if raw_val is not None else None
            entry = {
                "api": api,
                "api_address_format": "8bit_shifted",
                "instance": inst,
                "address_expr": addr_expr,
                "address_arg": raw_val,
                "address_arg_hex": f"0x{raw_val:02X}" if raw_val is not None else None,
                "has_left_shift": has_shift,
                "expected_wire_7bit": f"0x{wire_7bit:02X}" if wire_7bit is not None else None,
                "resolution": "conditional" if line_no in cond_lines else r_stat,
                "source": src,
            }
            i2c_calls.append(entry)

        # Non-HAL 7-bit I2C APIs (Arduino Wire / ESP-IDF / Pico SDK) to prevent false positives
        for m in _SEVEN_BIT_I2C_CALL_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            api, arg_blob = m.group(1), m.group(2)
            parts = [p.strip() for p in arg_blob.split(",")]
            addr_expr = parts[0] if api.startswith("Wire") else (parts[1] if len(parts) > 1 else parts[0])
            fn_name = _enclosing_function(functions, line_no)
            raw_val, r_stat = _resolve_int_expr(addr_expr, define_map)
            i2c_calls.append({
                "api": api,
                "api_address_format": "7bit",
                "instance": i2c_instance_label(api) or i2c_instance_label(fn_name),
                "address_expr": addr_expr,
                "address_arg": raw_val,
                "address_arg_hex": f"0x{raw_val:02X}" if raw_val is not None else None,
                "has_left_shift": "<<" in addr_expr,
                "expected_wire_7bit": f"0x{raw_val:02X}" if raw_val is not None else None,
                "resolution": "conditional" if line_no in cond_lines else r_stat,
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        # RCC OscInit / ClkInit (HSE / HSI / PLL / APB dividers)
        for m in re.finditer(
            r"(?:RCC_OscInitStruct|RCC_ClkInitStruct)\."
            r"(OscillatorType|HSEState|HSIState|PLL\.PLLState|PLL\.PLLSource|PLL\.PLLMUL|"
            r"SYSCLKSource|AHBCLKDivider|APB1CLKDivider|APB2CLKDivider)\s*=\s*([A-Za-z0-9_]+)\s*;",
            scan_code,
        ):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            field_k, val_k = m.group(1), m.group(2)
            fn_name = _enclosing_function(functions, line_no)
            clocks[f"RCC.{field_k}"] = val_k
            clock_params[field_k] = {
                "value": val_k,
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
                "resolution": "conditional" if line_no in cond_lines else "literal",
            }

        # __HAL_RCC_*_CLK_ENABLE()
        for m in _RCC_CLK_ENABLE_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            fn_name = _enclosing_function(functions, line_no)
            rcc_enabled.append({
                "peripheral": m.group(1),
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        # SPI Init configs (CPOL / CPHA / NSS / Prescaler / DataSize)
        for m in _SPI_FIELD_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            handle, field_k, val_k = m.group(1), m.group(2), m.group(3)
            fn_name = _enclosing_function(functions, line_no)
            inst = spi_instance_label(handle) or spi_instance_label(fn_name)
            if inst:
                spi_configs.setdefault(inst, {"instance": inst})[field_k] = {
                    "value": val_k,
                    "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
                    "resolution": "conditional" if line_no in cond_lines else "literal",
                }

        # Detect premature CS deassert right after async HAL_SPI_*_DMA / _IT
        for m in _HAL_SPI_ASYNC_CALL_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            api, handle = m.group(1), m.group(2)
            fn_name = _enclosing_function(functions, line_no)
            inst = spi_instance_label(handle) or spi_instance_label(fn_name)
            tail_end = min(len(scan_code), m.end() + 260)
            tail = scan_code[m.end():tail_end]
            brace_stop = tail.find("}")
            if brace_stop != -1:
                tail = tail[:brace_stop]
            cs_m = _GPIO_CS_HIGH_RE.search(tail)
            if cs_m and not re.search(r"\bwhile\s*\(|\bHAL_SPI_GetState\b|\bDMA_FLAG|\bTC\b", tail[:cs_m.start()]):
                cs_line = _line_of_offset(scan_code, m.end() + cs_m.start())
                if cs_line in disabled_lines:
                    continue
                spi_cs_hazards.append({
                    "instance": inst,
                    "api": api,
                    "cs_port": cs_m.group(1).strip(),
                    "cs_pin": cs_m.group(2).strip(),
                    "issue": "cs_deasserted_immediately_after_async_spi",
                    "resolution": "conditional" if line_no in cond_lines else "literal",
                    "source": _source_anchor(evidence_id, file_name, line_no, cs_line, function=fn_name),
                })

        # NVIC enables, priorities, peripheral IT enables
        for m in _NVIC_ENABLE_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            nvic_enabled.append({
                "irq": m.group(1),
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        for m in _NVIC_PRIO_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            pre_v, _ = _resolve_int_expr(m.group(2), define_map)
            sub_v, _ = _resolve_int_expr(m.group(3), define_map)
            nvic_priorities.append({
                "irq": m.group(1),
                "preempt": pre_v if pre_v is not None else m.group(2).strip(),
                "sub": sub_v if sub_v is not None else m.group(3).strip(),
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        for m in _IT_ENABLE_CALL_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            api, handle = m.group(1), m.group(2)
            inst = peripheral_instance_label(handle) or peripheral_instance_label(fn_name)
            it_enables.append({
                "api": api,
                "handle": handle,
                "instance": inst,
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        # Inspect IRQHandler / HAL_*Callback functions for HAL_Delay deadlock or missing flag clear
        code_lines = code.splitlines()
        for sp in functions:
            fname = sp["name"]
            is_isr = fname.endswith("_IRQHandler") or fname.endswith("Callback")
            if not is_isr:
                continue
            body_lines = code_lines[sp["line_start"] - 1:sp["line_end"]]
            body_txt = "\n".join(body_lines)
            rec = {
                "name": fname,
                "is_callback": fname.endswith("Callback"),
                "calls_hal_handler": bool(re.search(r"\bHAL_[A-Z0-9_]+_IRQHandler\s*\(", body_txt)),
                "clears_flag": bool(re.search(r"CLEAR_(?:FLAG|IT|PENDING)|__HAL_[A-Z0-9_]+_CLEAR|->(?:SR|ICR|PR)\s*[=&]", body_txt)),
                "source": _source_anchor(evidence_id, file_name, sp["line_start"], sp["line_end"], function=fname),
            }
            irq_handlers.append(rec)
            for rel_i, ln in enumerate(body_lines):
                if re.search(r"\bHAL_Delay\s*\(", ln):
                    abs_ln = sp["line_start"] + rel_i
                    irq_hazards.append({
                        "issue": "blocking_hal_delay_in_isr",
                        "function": fname,
                        "source": _source_anchor(evidence_id, file_name, abs_ln, abs_ln, function=fname),
                    })
            if fname.endswith("_IRQHandler") and fname not in ("SysTick_Handler", "PendSV_Handler", "SVC_Handler", "HardFault_Handler", "NMI_Handler"):
                if not rec["calls_hal_handler"] and not rec["clears_flag"]:
                    irq_hazards.append({
                        "issue": "isr_missing_flag_clear",
                        "function": fname,
                        "source": rec["source"],
                    })

        # DMA configuration, link, direction conflict, and CCMRAM/DTCM DMA buffer check
        for m in _DMA_FIELD_RE.finditer(code):
            handle = m.group(1)
            field_k = m.group(2) or "Instance"
            val_k = m.group(3)
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            dma_configs.setdefault(handle, {"handle": handle})[field_k] = {
                "value": val_k,
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            }

        for m in _DMA_LINK_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            dma_links.append({
                "peripheral_handle": m.group(1),
                "peripheral": peripheral_instance_label(m.group(1)) or peripheral_instance_label(fn_name),
                "role": m.group(2),
                "dma_handle": m.group(3),
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        # Check direction mismatch on linked TX/RX DMA handles
        for link in dma_links:
            dcfg = dma_configs.get(link["dma_handle"]) or {}
            dir_entry = dcfg.get("Direction")
            if not dir_entry:
                continue
            dir_val = str(dir_entry["value"]).upper()
            role_low = link["role"].lower()
            if "tx" in role_low and "PERIPH_TO_MEMORY" in dir_val:
                dma_hazards.append({
                    "issue": "dma_direction_mismatch",
                    "dma_handle": link["dma_handle"],
                    "peripheral": link.get("peripheral") or link["peripheral_handle"],
                    "role": link["role"],
                    "direction": dir_val,
                    "expected": "DMA_MEMORY_TO_PERIPH",
                    "source": dir_entry["source"],
                })
            elif "rx" in role_low and "MEMORY_TO_PERIPH" in dir_val:
                dma_hazards.append({
                    "issue": "dma_direction_mismatch",
                    "dma_handle": link["dma_handle"],
                    "peripheral": link.get("peripheral") or link["peripheral_handle"],
                    "role": link["role"],
                    "direction": dir_val,
                    "expected": "DMA_PERIPH_TO_MEMORY",
                    "source": dir_entry["source"],
                })

        # Detect buffers placed in CCMRAM/DTCM passed into HAL_*_DMA calls
        non_dma_bufs: dict[str, dict] = {}
        for m in _CCMRAM_DECL_RE.finditer(code):
            sec_name, var_name = m.group(1), m.group(2)
            line_no = _line_of_offset(code, m.start())
            non_dma_bufs[var_name] = {
                "section": sec_name,
                "source": _source_anchor(evidence_id, file_name, line_no),
            }
        if non_dma_bufs:
            for m in _HAL_DMA_CALL_RE.finditer(code):
                api, handle, buf_var = m.group(1), m.group(2), m.group(3)
                if buf_var in non_dma_bufs:
                    line_no = _line_of_offset(code, m.start())
                    fn_name = _enclosing_function(functions, line_no)
                    dma_hazards.append({
                        "issue": "dma_buffer_in_non_dma_ram",
                        "api": api,
                        "peripheral": peripheral_instance_label(handle) or handle,
                        "buffer": buf_var,
                        "section": non_dma_bufs[buf_var]["section"],
                        "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
                    })

        # Watchdog (IWDG/WWDG) config & refresh calls
        for m in _IWDG_FIELD_RE.finditer(code):
            handle, field_k, rhs = m.group(1), m.group(2), m.group(3).strip()
            if not re.search(r"wdt|wdg", handle, re.I):
                continue
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            int_v, r_stat = _resolve_int_expr(rhs, define_map)
            watchdog_config[field_k.lower()] = {
                "value": int_v if int_v is not None else rhs,
                "raw": rhs,
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
                "resolution": "conditional" if line_no in cond_lines else r_stat,
            }

        for m in _WDT_REFRESH_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            watchdog_config["refresh_calls"].append({
                "api": m.group(1),
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        # Sleep / Wakeup calls
        for m in _PWR_SLEEP_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            fn_name = _enclosing_function(functions, line_no)
            sleep_calls.append({
                "api": m.group(1),
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        # GPIO_InitStruct blocks bound to HAL_GPIO_Init(GPIOx, ...)
        for m in re.finditer(
            r"GPIO_InitStruct\.Pin\s*=\s*((?:GPIO_PIN_\d+\s*\|\s*)*GPIO_PIN_\d+)",
            code,
        ):
            tail = code[m.end():m.end() + 600]
            port_m = re.search(r"HAL_GPIO_Init\s*\(\s*GPIO([A-G])", tail)
            if not port_m:
                continue
            block = code[m.start():m.end() + port_m.end()]
            mode_m = re.search(r"GPIO_InitStruct\.Mode\s*=\s*([A-Za-z0-9_]+)", block)
            pull_m = re.search(r"GPIO_InitStruct\.Pull\s*=\s*([A-Za-z0-9_]+)", block)
            alt_m = re.search(r"GPIO_InitStruct\.Alternate\s*=\s*([A-Za-z0-9_]+)", block)
            line_no = _line_of_offset(code, m.start())
            end_no = _line_of_offset(code, m.end() + port_m.end())
            fn_name = _enclosing_function(functions, line_no)
            src = _source_anchor(evidence_id, file_name, line_no, end_no, function=fn_name)
            mode_val = mode_m.group(1) if mode_m else "GPIO"
            pull_val = pull_m.group(1) if pull_m else None
            alt_val = alt_m.group(1) if alt_m else None
            for number in re.findall(r"GPIO_PIN_(\d{1,2})", m.group(1)):
                pin_name = f"P{port_m.group(1)}{number}"
                entry = pins.setdefault(pin_name, {})
                entry["Mode"] = mode_val
                if pull_val:
                    entry["Pull"] = pull_val
                if alt_val:
                    entry["Alternate"] = alt_val
                    entry.setdefault("Signal", alt_val)
                gpio_details.append({
                    "pin": pin_name,
                    "mode": mode_val,
                    "pull": pull_val,
                    "alternate": alt_val,
                    "source": src,
                    "resolution": "conditional" if line_no in cond_lines else "literal",
                })

        for m in PIN_TOKEN.finditer(code):
            pins.setdefault(m.group(1), {})

        # Track MX_*_Init / SystemClock_Config calls inside main()
        main_span = next((sp for sp in functions if sp["name"] == "main"), None)
        if main_span:
            main_lines = code.splitlines()[main_span["line_start"] - 1:main_span["line_end"]]
            for rel_idx, ln in enumerate(main_lines):
                abs_line = main_span["line_start"] + rel_idx
                for cm in re.finditer(r"\b(SystemClock_Config|HAL_Init|MX_[A-Za-z0-9_]+_Init)\s*\(", ln):
                    init_calls.append({
                        "callee": cm.group(1),
                        "source": _source_anchor(evidence_id, file_name, abs_line, function="main"),
                    })

    # Derive canonical CPOL / CPHA / spi_mode for every parsed SPI instance
    for inst, scfg in spi_configs.items():
        cpol_raw = str((scfg.get("CLKPolarity") or {}).get("value") or "").upper()
        cpha_raw = str((scfg.get("CLKPhase") or {}).get("value") or "").upper()
        cpol = 1 if "HIGH" in cpol_raw else (0 if "LOW" in cpol_raw else None)
        cpha = 1 if "2EDGE" in cpha_raw else (0 if "1EDGE" in cpha_raw else None)
        if cpol is not None:
            scfg["cpol"] = cpol
        if cpha is not None:
            scfg["cpha"] = cpha
        if cpol is not None and cpha is not None:
            scfg["spi_mode"] = cpol * 2 + cpha

    # Estimate STM32 IWDG timeout when Prescaler + Reload are present (LSI ~40 kHz nominal on F1, 32 kHz on F4)
    if "prescaler" in watchdog_config and "reload" in watchdog_config:
        p_raw = str(watchdog_config["prescaler"].get("raw") or "")
        pm = re.search(r"PRESCALER_(\d+)", p_raw, re.I)
        rel_v = watchdog_config["reload"].get("value")
        if pm and isinstance(rel_v, int) and rel_v > 0:
            div = int(pm.group(1))
            watchdog_config["estimated_timeout_ms_lsi40k"] = round((div * (rel_v + 1)) / 40.0, 1)
            watchdog_config["estimated_timeout_ms_lsi32k"] = round((div * (rel_v + 1)) / 32.0, 1)

    # Compute STM32F1/F4 PLL SYSCLK estimate if HSE + PLLMUL present and no explicit sysclk_hz
    if "sysclk_hz" not in clock_params and "hse_hz" in clock_params and "PLL.PLLMUL" in clock_params:
        mul_m = re.search(r"RCC_PLL_MUL(\d+)", str(clock_params["PLL.PLLMUL"]["value"]))
        if mul_m:
            est = clock_params["hse_hz"]["value"] * int(mul_m.group(1))
            clock_params["sysclk_hz_estimated"] = {
                "value": est,
                "source": clock_params["PLL.PLLMUL"]["source"],
                "resolution": "resolved",
            }

    conflicts = []
    mode_conflicts = []
    records = {}
    for pin, config in sorted(pins.items()):
        clean_cfg = {k: v for k, v in config.items() if not k.startswith("_")}
        if ir is not None:
            pattern = re.compile(r"(?<![A-Za-z0-9])" + re.escape(pin) + r"(?![0-9])", re.I)
            nets = sorted({
                n for c in ir.components()
                for n in list(c.pins.values()) + [p.get("net") for p in c.pads.values()]
                if n and pattern.search(n)
            })
        else:
            nets = []
        signal = clean_cfg.get("Signal") or clean_cfg.get("Alternate") or clean_cfg.get("Mode") or ""
        declared = _function_tokens(signal)
        actual = _function_tokens(" ".join(nets))
        record = {"pin": pin, "firmware": clean_cfg, "board_nets": nets}
        if declared and actual and not (declared & actual):
            record["conflict"] = True
            conflicts.append(record)
        elif nets:
            record["conflict"] = False
        # Detect I2C open-drain vs push-pull misconfiguration
        mode_s = str(clean_cfg.get("Mode") or "")
        is_i2c_pin = bool(
            re.search(r"I2C|SCL|SDA", signal, re.I)
            or any(re.search(r"(?:^|[_-])(?:I2C\d*_|IIC\d*_)?(?:SCL|SDA)(?:$|[_-])", n, re.I) for n in nets)
        )
        if is_i2c_pin and re.search(r"AF_PP|OUTPUT_PP", mode_s, re.I):
            src_detail = next((g["source"] for g in gpio_details if g["pin"] == pin), None)
            mc = {
                "pin": pin, "mode": mode_s, "signal": signal, "board_nets": nets,
                "issue": "i2c_push_pull_instead_of_open_drain",
                "source": src_detail,
            }
            record["mode_conflict"] = mc
            mode_conflicts.append(mc)
        records[pin] = record

    return {
        "evidence_id": evidence_id,
        "file": file_name,
        "sha256": sha256 or hashlib.sha256(raw).hexdigest(),
        "total_lines": total_lines,
        "truncated": truncated,
        "functions": functions[:80],
        "pins": records,
        "gpio_details": gpio_details[:60],
        "baud": baud,
        "uarts": uarts,
        "i2c_configs": i2c_configs,
        "i2c_calls": i2c_calls[:40],
        "spi_configs": spi_configs,
        "spi_cs_hazards": spi_cs_hazards[:20],
        "nvic_enabled": nvic_enabled[:40],
        "nvic_priorities": nvic_priorities[:40],
        "it_enables": it_enables[:40],
        "irq_handlers": irq_handlers[:40],
        "irq_hazards": irq_hazards[:20],
        "dma_configs": dma_configs,
        "dma_links": dma_links[:30],
        "dma_hazards": dma_hazards[:20],
        "watchdog_config": watchdog_config,
        "sleep_calls": sleep_calls[:20],
        "clocks": clocks,
        "clock_params": clock_params,
        "rcc_enabled": rcc_enabled[:40],
        "init_calls": init_calls[:40],
        "macros": dict(list(macros.items())[:60]),
        "conflicts": conflicts,
        "mode_conflicts": mode_conflicts,
        "note": (
            "固件静态配置仅表示代码声明，不能单独证实板上已运行该构建；"
            "已保留行号剔除注释，未检出配置不代表不存在。"
        ),
    }


def read_firmware_snippet(evidence_id: str, file_name: str, raw: bytes, *,
                          query: str | None = None, function: str | None = None,
                          start_line: int | None = None, end_line: int | None = None,
                          max_lines: int = 80) -> dict:
    """Return a bounded, line-numbered, secret-redacted read-only slice of text/firmware."""
    text = decode_text(raw[:MAX_FIRMWARE_BYTES])
    lines = text.splitlines()
    total = len(lines)
    max_lines = max(1, min(int(max_lines), 160))

    if function:
        code = strip_comments_preserve_lines(text)
        spans = _find_function_spans(code)
        hit = next((sp for sp in spans if sp["name"] == function), None)
        if hit is None:
            hit = next((sp for sp in spans if function.lower() in sp["name"].lower()), None)
        if hit is None:
            return {
                "evidence_id": evidence_id, "file": file_name, "total_lines": total,
                "found": False, "note": f"未在 {file_name} 中找到函数 {function}。",
            }
        start_line = hit["line_start"]
        end_line = min(hit["line_end"], start_line + max_lines - 1)
    elif query:
        needle = query.strip().lower()
        hits = [idx for idx, ln in enumerate(lines, 1) if needle in ln.lower()]
        if not hits:
            return {
                "evidence_id": evidence_id, "file": file_name, "total_lines": total,
                "found": False, "note": f"未在 {file_name} 中找到关键词 {query}。",
            }
        first = hits[0]
        start_line = max(1, first - 5)
        end_line = min(total, start_line + max_lines - 1)
    else:
        start_line = max(1, int(start_line or 1))
        end_line = min(total, int(end_line if end_line is not None else start_line + max_lines - 1))

    if end_line < start_line:
        end_line = start_line
    truncated = (end_line - start_line + 1) > max_lines
    if truncated:
        end_line = start_line + max_lines - 1

    slice_lines = []
    for ln_no in range(start_line, min(end_line, total) + 1):
        redacted, _ = redact_sensitive_text(lines[ln_no - 1])
        slice_lines.append({"line": ln_no, "text": redacted[:400]})
    return {
        "evidence_id": evidence_id,
        "file": file_name,
        "total_lines": total,
        "found": True,
        "line_start": start_line,
        "line_end": min(end_line, total),
        "truncated": truncated,
        "lines": slice_lines,
    }
