"""Read-only deterministic firmware configuration extractor (STM32 HAL, .ioc, ESP-IDF, Arduino, Zephyr, .ld).

Pure Python standard library.  Never executes user code, macros, compilers, or
external processes.  Every extracted configuration item carries an exact source
anchor (``evidence_id``, ``file``, ``function``, ``line_start``, ``line_end``)
and an explicit ``resolution`` status (``literal``, ``resolved``, ``conditional``,
``ambiguous``, or ``unresolved``).
"""
from __future__ import annotations

import hashlib
import math
import re

from .runtime import redact_sensitive_text

PIN_TOKEN = re.compile(r"\b(P[A-G]\d{1,2}|GPIO_NUM_\d{1,2})\b")
FUNCTION_TOKENS = (
    "TX", "RX", "SCL", "SDA", "SCK", "MOSI", "MISO", "NSS", "PWM",
    "TIM", "ADC", "DAC", "EXTI", "WKUP", "MCO", "NRST", "BOOT",
    "SWDIO", "SWCLK", "CAN", "USB", "RS485",
)

_SECRET_MACRO_RE = re.compile(
    r"(?i)(?:password|passwd|pwd|psk|wifi[_-]?pass(?:word)?|secret|api[_-]?key|token|private[_-]?key)"
)

_C_COMMENT_OR_STRING = re.compile(
    r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|/\*.*?\*/|//[^\n]*',
    re.S,
)
_LPUART_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?lpuart)(\d+)(?![0-9])", re.I)
_UART_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:usart|uart|huart|uart_num_)(\d+)(?![0-9])", re.I)
_I2C_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?i2c|iic|i2c_num_)(\d+)(?![0-9])", re.I)
_SPI_NUM_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?spi|spi_host_)(\d+)(?![0-9])", re.I)
_SPI_ALIAS_RE = re.compile(r"(?<![A-Za-z0-9])(hspi|vspi)(?:_host)?(?![A-Za-z0-9])", re.I)
_TIM_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?tim)(\d+)(?![0-9])", re.I)
_CAN_INST_RE = re.compile(r"(?<![A-Za-z0-9])(?:h?(?:fd)?can)(\d+)(?![0-9])", re.I)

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
_WDT_REFRESH_RE = re.compile(r"\b(HAL_IWDG_Refresh|HAL_WWDG_Refresh|LL_IWDG_ReloadCounter|esp_task_wdt_reset)\s*\(")
_PWR_SLEEP_RE = re.compile(
    r"\b(HAL_PWR_Enter(?:SLEEP|STOP|STANDBY)Mode|HAL_PWR_EnableWakeUpPin|HAL_PWREx_EnterSTOP\dMode)\s*\("
)
# Stage 3 (P2) patterns: RTOS, Bootloader/VTOR, Linker .ld, Flash/EEPROM, CAN/RS485/USB, multi-MCU
_LD_MEMORY_LINE_RE = re.compile(
    r"^\s*([A-Za-z_]\w*)\s*(?:\([^)]*\))?\s*:\s*ORIGIN\s*=\s*(0x[0-9a-fA-F]+|\d+)\s*,\s*LENGTH\s*=\s*([0-9]+[kKmM]?)",
    re.M | re.I,
)
_LD_SYM_ASSIGN_RE = re.compile(
    r"^\s*(_Min_Stack_Size|_Min_Heap_Size|_estack)\s*=\s*(0x[0-9a-fA-F]+|\d+)\s*;",
    re.M,
)
_SCB_VTOR_RE = re.compile(r"\bSCB\s*->\s*VTOR\s*=\s*([^;\n]+);")
_SET_MSP_RE = re.compile(r"\b__set_MSP\s*\(\s*([^)\n]+)\s*\)")
_XTASK_CREATE_RE = re.compile(
    r"\b(xTaskCreatePinnedToCore|xTaskCreate)\s*\(\s*([A-Za-z_]\w*)\s*,\s*\"([^\"]*)\"\s*,\s*([^,\n]+?)\s*,\s*[^,\n]+?\s*,\s*([^,)\n]+)",
)
_OSTHREAD_NEW_RE = re.compile(
    r"\bosThreadNew\s*\(\s*([A-Za-z_]\w*)\s*,\s*[^,\n]+?\s*,\s*&?\s*([A-Za-z_]\w*)\s*\)"
)
_RT_THREAD_CREATE_RE = re.compile(
    r"\brt_thread_create\s*\(\s*\"([^\"]*)\"\s*,\s*([A-Za-z_]\w*)\s*,\s*[^,\n]+?\s*,\s*([^,\n]+?)\s*,\s*([^,\n]+)"
)
_RTOS_NON_FROMISR_RE = re.compile(
    r"\b(xQueueSend|xQueueSendToBack|xQueueSendToFront|xQueueReceive|xSemaphoreGive|xSemaphoreTake|xTaskNotify|xTaskNotifyGive|vTaskDelay|vTaskDelayUntil|osDelay|osMutexAcquire|rt_thread_mdelay)\s*\("
)
_RTOS_FROMISR_RE = re.compile(r"\b([A-Za-z_]\w*FromISR)\s*\(")
_FLASH_OP_RE = re.compile(
    r"\b(HAL_FLASH_Program|HAL_FLASHEx_Erase|HAL_FLASH_Unlock|HAL_FLASH_Lock|esp_flash_write|nvs_commit)\s*\("
)
_CAN_FIELD_RE = re.compile(
    r"\b([A-Za-z_]\w*can\w*)\.Init\.(Prescaler|Mode|SyncJumpWidth|TimeSeg1|TimeSeg2|AutoBusOff|NominalPrescaler|NominalTimeSeg1|NominalTimeSeg2)\s*=\s*([A-Za-z0-9_]+)\s*;"
    r"|\b([A-Za-z_]\w*filter\w*)\.(FilterActivation|FilterIdHigh|FilterMaskIdHigh)\s*=\s*([A-Za-z0-9_]+)\s*;",
    re.I,
)
_HAL_UART_ASYNC_TX_RE = re.compile(
    r"\b(HAL_UART_Transmit_(?:DMA|IT))\s*\(\s*&?\s*([A-Za-z_]\w*)",
)
_GPIO_DE_LOW_RE = re.compile(
    r"\bHAL_GPIO_WritePin\s*\(\s*([^,\n]+?)\s*,\s*([^,\n]+?)\s*,\s*(GPIO_PIN_RESET|0)\s*\)",
)
_RS485_PIN_HINT_RE = re.compile(
    r"(?:^|[^A-Za-z0-9])(?:RS485|485|DE|DE_?RE|RE_?DE|RS485_?DIR|TX_?EN|DRV_?EN)(?:$|[^A-Za-z0-9])",
    re.I,
)
_USB_CLK_SRC_RE = re.compile(
    r"(?:PeriphClkInit\.UsbClockSelection|RCC_USBCLKSOURCE_[A-Za-z0-9_]+|RCC\.USB[A-Za-z0-9_]*)\s*(?:=\s*([A-Za-z0-9_]+))?"
)
_ARDUINO_SERIAL_RE = re.compile(r"\b(Serial\d?)\s*\.\s*begin\s*\(\s*([^,)\n]+)")
_ARDUINO_SPI_SETTINGS_RE = re.compile(
    r"\bSPISettings\s*\(\s*([^,\n]+?)\s*,\s*([^,\n]+?)\s*,\s*(SPI_MODE[0-3])\s*\)"
)
_ESP_UART_BAUD_RE = re.compile(r"\.baud_rate\s*=\s*([^,\n}]+)")
_ESP_SPI_MODE_RE = re.compile(r"\.mode\s*=\s*([0-3])\b")
_ESP_I2C_V5_ADDR_RE = re.compile(r"\.device_address\s*=\s*([^,\n}]+)")
_ESP_TWAI_TIMING_RE = re.compile(r"\bTWAI_TIMING_CONFIG_(25|50|100|125|250|500|800)KBITS\s*\(|\bTWAI_TIMING_CONFIG_(1)MBITS\s*\(")
_ESP_TWAI_MODE_RE = re.compile(r"\b(TWAI_MODE_NO_ACK|TWAI_MODE_LISTEN_ONLY)\b")
_ESP_GPIO_PIN_RE = re.compile(
    r"(?:GPIO_NUM_(\d{1,2})\b|1U?LL?\s*<<\s*(?:GPIO_NUM_)?(\d{1,2})\b)"
)
_LL_USART_BAUD_RE = re.compile(
    r"\bLL_USART_SetBaudRate\s*\(\s*(LPUART\d+|USART\d+|UART\d+)\s*(?:,[^,\n]+){2,3},\s*([^)\n]+)\)"
)
_LL_CLK_EN_RE = re.compile(r"\bLL_(?:AHB|APB)\d*_GRP\d*_EnableClock\s*\(\s*LL_[A-Z0-9_]*_PERIPH_([A-Z0-9_]+)\s*\)")
_ZEPHYR_PROP_RE = re.compile(
    r"^\s*(current-speed|clock-frequency|bus-speed|reg)\s*=\s*<\s*([^>]+?)\s*>\s*;",
    re.M,
)
_KCONFIG_LINE_RE = re.compile(r"^\s*(CONFIG_[A-Z0-9_]+)\s*=\s*(.+?)\s*$", re.M)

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
    raw = str(text or "")
    # Always prefer an explicitly numbered SPI instance before checking HSPI/VSPI aliases
    m_num = _SPI_NUM_INST_RE.search(raw)
    if m_num:
        return f"SPI{int(m_num.group(1))}"
    m_alias = _SPI_ALIAS_RE.search(raw)
    if m_alias:
        return "SPI2" if m_alias.group(1).lower() == "hspi" else "SPI3"
    return None


def tim_instance_label(text: str | None) -> str | None:
    m = _TIM_INST_RE.search(str(text or ""))
    return f"TIM{int(m.group(1))}" if m else None


def can_instance_label(text: str | None) -> str | None:
    m = _CAN_INST_RE.search(str(text or ""))
    if not m:
        return None
    prefix = "FDCAN" if "fdcan" in m.group(0).lower() else "CAN"
    return f"{prefix}{int(m.group(1))}"


def peripheral_instance_label(text: str | None) -> str | None:
    for fn in (uart_instance_label, i2c_instance_label, spi_instance_label,
               can_instance_label, tim_instance_label):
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
    if len(s) > 24 or not _INT_LITERAL_RE.fullmatch(s):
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


def _parse_size_bytes(tok: str) -> int | None:
    s = tok.strip()
    if len(s) > 20:
        return None
    m = re.fullmatch(r"(\d+)\s*([kKmM]?)", s)
    if not m:
        return _parse_int_literal(s)
    val = int(m.group(1))
    suf = m.group(2).lower()
    if suf == "k":
        return val * 1024
    if suf == "m":
        return val * 1024 * 1024
    return val


def _detect_platform(file_name: str, text: str) -> str:
    low = file_name.lower()
    if low.endswith(".ld"):
        return "linker_script"
    if low.endswith((".dts", ".dtsi")):
        return "zephyr_dts"
    if low.endswith((".conf", ".ini")) or low.endswith("sdkconfig"):
        return "kconfig"
    if low.endswith(".ioc"):
        return "stm32_hal"
    if low.endswith(".ino") or re.search(r"\b(?:Serial\d?\.begin|Wire\d?\.beginTransmission|pinMode|digitalWrite)\s*\(", text):
        return "arduino"
    if re.search(
        r"\b(?:esp_err_t|uart_param_config|i2c_master_write_to_device|i2c_new_master_bus|"
        r"i2c_device_config_t|i2c_master_bus_add_device|twai_driver_install|twai_timing_config_t|"
        r"twai_general_config_t|TWAI_TIMING_CONFIG_|TWAI_MODE_|xTaskCreatePinnedToCore|"
        r"gpio_config_t|gpio_set_direction|gpio_set_pull_mode|ESP_LOG[IWE])",
        text,
    ):
        return "esp_idf"
    if re.search(
        r"\b(?:HAL_[A-Z]|__HAL_[A-Z]|LL_(?:USART|GPIO|IWDG|AHB|APB)|STM32|GPIO_MODE_AF_|RCC_OscInitStruct)",
        text,
    ):
        return "stm32_hal"
    return "generic_c"


def parse_firmware(evidence_id: str, file_name: str, raw: bytes,
                   sha256: str | None = None, ir=None, *, headers=None) -> dict:
    """Parse ``.ioc`` / STM32 HAL / ESP-IDF / Arduino / Zephyr / ``.ld`` firmware files."""
    truncated = len(raw) > MAX_FIRMWARE_BYTES
    effective_raw = raw[:MAX_FIRMWARE_BYTES] if truncated else raw
    text = decode_text(effective_raw)
    lines = text.splitlines()
    total_lines = len(lines)
    code = strip_comments_preserve_lines(text)
    scan_code = strip_comments_and_strings_preserve_lines(text)
    platform = _detect_platform(file_name, code)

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
    # Stage 3 (P2) structures
    linker_regions: list[dict] = []
    bootloader_vtor: dict = {"vtor_writes": [], "jump_sites": [], "hazards": []}
    rtos_config: dict = {}
    rtos_tasks: list[dict] = []
    rtos_hazards: list[dict] = []
    state_machine_hazards: list[dict] = []
    flash_eeprom_ops: list[dict] = []
    flash_eeprom_hazards: list[dict] = []
    can_configs: dict[str, dict] = {}
    can_hazards: list[dict] = []
    rs485_hazards: list[dict] = []
    usb_config: dict = {}
    esp32_strapping_hazards: list[dict] = []
    isr_fromisr_functions: list[str] = []

    is_ioc = file_name.lower().endswith(".ioc")
    is_ld = platform == "linker_script"
    is_dts = platform == "zephyr_dts"
    is_kconfig = platform == "kconfig"
    if is_ld:
        for m in _LD_MEMORY_LINE_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            reg_name = m.group(1).upper()
            origin_v = _parse_int_literal(m.group(2))
            length_v = _parse_size_bytes(m.group(3))
            if origin_v is not None:
                linker_regions.append({
                    "name": reg_name,
                    "origin": origin_v,
                    "origin_hex": f"0x{origin_v:08X}",
                    "length_bytes": length_v,
                    "source": _source_anchor(evidence_id, file_name, line_no),
                })
        for m in _LD_SYM_ASSIGN_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            sym_name = m.group(1)
            val = _parse_int_literal(m.group(2))
            if val is not None:
                macros[sym_name] = f"0x{val:X}"
                bootloader_vtor[sym_name] = {
                    "value": val, "hex": f"0x{val:X}",
                    "source": _source_anchor(evidence_id, file_name, line_no),
                }
    elif is_kconfig:
        for m in _KCONFIG_LINE_RE.finditer(text):
            line_no = _line_of_offset(text, m.start())
            k_name, k_val = m.group(1), m.group(2).strip().strip('"')
            if _SECRET_MACRO_RE.search(k_name):
                macros[k_name] = "***"
                continue
            macros[k_name] = redact_sensitive_text(k_val)[0]
            int_v = _parse_int_literal(k_val)
            src = _source_anchor(evidence_id, file_name, line_no)
            if k_name in (
                "CONFIG_ESP_MAIN_TASK_STACK_SIZE", "CONFIG_MAIN_STACK_SIZE",
                "CONFIG_FREERTOS_HZ", "CONFIG_ESP_TASK_WDT_TIMEOUT_S",
                "CONFIG_FREERTOS_CHECK_STACKOVERFLOW_CANARY",
            ):
                rtos_config[k_name] = {"value": int_v if int_v is not None else k_val, "source": src}
            elif k_name == "CONFIG_CAN_DEFAULT_BITRATE" and int_v:
                can_configs.setdefault("CAN1", {"instance": "CAN1"})["bitrate_bps"] = {
                    "value": int_v, "source": src, "resolution": "literal",
                }
    elif is_dts:
        cur_node = "DTS"
        for line_no, line in enumerate(code.splitlines(), 1):
            nm = re.match(r"^\s*&?([A-Za-z_][A-Za-z0-9_@-]*)\s*\{", line)
            if nm:
                cur_node = nm.group(1)
            pm = _ZEPHYR_PROP_RE.search(line)
            if not pm:
                continue
            prop = pm.group(1)
            val_tokens = pm.group(2).strip().split()
            if not val_tokens:
                continue
            raw_val = val_tokens[0]
            int_v = _parse_int_literal(raw_val)
            src = _source_anchor(evidence_id, file_name, line_no)
            if prop == "current-speed" and int_v:
                inst = uart_instance_label(cur_node) or cur_node.upper()
                uarts.setdefault(inst, {"instance": inst}).update({
                    "baud": int_v, "baud_source": src, "resolution": "literal",
                })
                baud.append({"key": f"{cur_node}.current-speed", "baud": int_v, "instance": inst, "source": src, "resolution": "literal"})
            elif prop == "clock-frequency" and int_v:
                if "i2c" in cur_node.lower():
                    inst = i2c_instance_label(cur_node) or "I2C1"
                    i2c_configs.setdefault(inst, {"instance": inst})["ClockSpeed"] = {"value": int_v, "source": src, "resolution": "literal"}
                else:
                    clocks[f"{cur_node}.clock-frequency"] = str(int_v)
            elif prop == "bus-speed" and int_v:
                inst = can_instance_label(cur_node) or "CAN1"
                can_configs.setdefault(inst, {"instance": inst})["bitrate_bps"] = {"value": int_v, "source": src, "resolution": "literal"}
    elif is_ioc:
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
                t in key for t in ("HSE", "HSI", "LSE", "SYSCLK", "APB", "PLL", "HCLK", "USB", "48MHZ")
            ):
                clocks[key] = value
                try:
                    fval = float(value)
                    num_v = int(fval) if (math.isfinite(fval) and abs(fval) <= 1e12) else None
                except (ValueError, OverflowError):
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
                elif key in ("RCC.USB_Freq_Value", "RCC.48MHZClocksFreq_Value", "RCC.USBFreq_Value") and num_v:
                    usb_config["usb_clk_hz"] = {"value": num_v, "source": src, "resolution": "literal"}

            m_can_ioc = re.match(r"^((?:FD)?CAN\d+)\.(Prescaler|TimeSeg1|TimeSeg2|Mode|AutoBusOff|NominalPrescaler|NominalTimeSeg1|NominalTimeSeg2)$", key, re.I)
            if m_can_ioc:
                c_inst = m_can_ioc.group(1).upper()
                c_val_i = _parse_int_literal(value)
                can_configs.setdefault(c_inst, {"instance": c_inst})[m_can_ioc.group(2)] = {
                    "value": c_val_i if c_val_i is not None else value,
                    "source": src, "resolution": "literal",
                }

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
            definitions = []
            if int_v is None and headers and r_stat == "unresolved" and line_no not in cond_lines:
                int_v, definitions = headers.resolve(rhs, line_no)
                if definitions:
                    r_stat = "resolved"
            if line_no in cond_lines and r_stat in ("literal", "resolved"):
                r_stat = "conditional"
            macros[lhs] = redact_sensitive_text(rhs)[0]
            if int_v is not None:
                inst = uart_instance_label(lhs) or uart_instance_label(fn_name)
                b_entry = {"key": lhs, "baud": int_v, "source": src, "resolution": r_stat}
                if definitions:
                    b_entry["definitions"] = definitions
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
            definitions = []
            if raw_val is None and headers and r_stat == "unresolved" and line_no not in cond_lines:
                raw_val, definitions = headers.resolve(addr_expr, line_no)
                if definitions:
                    r_stat = "resolved"
                    has_shift |= any("<<" in headers.values[a["field"]][0] for a in definitions)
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
            if definitions:
                entry["definitions"] = definitions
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

        # RCC OscInit / ClkInit (HSE / HSI / PLL F1+F4+F7+H7+G4 / APB dividers)
        for m in re.finditer(
            r"(?:RCC_OscInitStruct|RCC_ClkInitStruct)\."
            r"(OscillatorType|HSEState|HSIState|PLL\.PLLState|PLL\.PLLSource|PLL\.PLLMUL|"
            r"PLL\.PLLM|PLL\.PLLN|PLL\.PLLP|PLL\.PLLQ|PLL\.PLLR|"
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
                if abs_line in disabled_lines:
                    continue
                for cm in re.finditer(r"\b(SystemClock_Config|HAL_Init|MX_[A-Za-z0-9_]+_Init)\s*\(", ln):
                    init_calls.append({
                        "callee": cm.group(1),
                        "source": _source_anchor(evidence_id, file_name, abs_line, function="main"),
                    })

        # ------------------------------------------------------------------ #
        # Stage 3 (P2) C/C++/Arduino/ESP-IDF extractors
        # ------------------------------------------------------------------ #
        # 1) RTOS configuration macros & task declarations
        for macro_k in (
            "configTOTAL_HEAP_SIZE", "configMINIMAL_STACK_SIZE",
            "configCHECK_FOR_STACK_OVERFLOW", "configMAX_SYSCALL_INTERRUPT_PRIORITY",
            "configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY", "configTICK_RATE_HZ",
            "VECT_TAB_OFFSET", "FLASH_BASE",
        ):
            if macro_k in define_map:
                int_v, r_stat = _resolve_int_expr(define_map[macro_k][-1], define_map)
                m_loc = re.search(rf"^\s*#\s*define\s+{re.escape(macro_k)}\b", code, re.M)
                ln_no = _line_of_offset(code, m_loc.start()) if m_loc else 1
                if ln_no not in disabled_lines:
                    rec = {
                        "value": int_v if int_v is not None else define_map[macro_k][-1],
                        "raw": define_map[macro_k][-1],
                        "resolution": "conditional" if ln_no in cond_lines else r_stat,
                        "source": _source_anchor(evidence_id, file_name, ln_no),
                    }
                    if macro_k in ("VECT_TAB_OFFSET", "FLASH_BASE"):
                        bootloader_vtor[macro_k.lower()] = rec
                    else:
                        rtos_config[macro_k] = rec

        for m in _XTASK_CREATE_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            if line_no in disabled_lines:
                continue
            api, entry_fn, task_name, stack_expr, prio_expr = (
                m.group(1), m.group(2), m.group(3), m.group(4).strip(), m.group(5).strip(),
            )
            stack_v, s_res = _resolve_int_expr(stack_expr, define_map)
            prio_v, _ = _resolve_int_expr(prio_expr, define_map)
            fn_name = _enclosing_function(functions, line_no)
            unit = "bytes" if (api == "xTaskCreatePinnedToCore" or platform == "esp_idf") else "words"
            src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
            t_rec = {
                "api": api, "name": task_name or entry_fn, "entry": entry_fn,
                "stack": stack_v if stack_v is not None else stack_expr,
                "stack_unit": unit,
                "priority": prio_v if prio_v is not None else prio_expr,
                "resolution": "conditional" if line_no in cond_lines else s_res,
                "source": src,
            }
            rtos_tasks.append(t_rec)
            if isinstance(stack_v, int) and ((unit == "words" and stack_v <= 128) or (unit == "bytes" and stack_v <= 1024)):
                rtos_hazards.append({
                    "issue": "small_task_stack",
                    "task": t_rec["name"], "stack": stack_v, "stack_unit": unit,
                    "source": src,
                })

        for m in _RT_THREAD_CREATE_RE.finditer(code):
            line_no = _line_of_offset(code, m.start())
            if line_no in disabled_lines:
                continue
            t_name, entry_fn, stack_expr, prio_expr = m.group(1), m.group(2), m.group(3).strip(), m.group(4).strip()
            stack_v, s_res = _resolve_int_expr(stack_expr, define_map)
            prio_v, _ = _resolve_int_expr(prio_expr, define_map)
            src = _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no))
            rtos_tasks.append({
                "api": "rt_thread_create", "name": t_name or entry_fn, "entry": entry_fn,
                "stack": stack_v if stack_v is not None else stack_expr, "stack_unit": "bytes",
                "priority": prio_v if prio_v is not None else prio_expr,
                "resolution": "conditional" if line_no in cond_lines else s_res,
                "source": src,
            })

        # RTOS ISR hazards: non-FromISR API inside true ISR/HAL callback, exact IRQ matching for MaxSysCall
        scan_lines = scan_code.splitlines()
        max_sys_prio = (rtos_config.get("configLIBRARY_MAX_SYSCALL_INTERRUPT_PRIORITY") or {}).get("value")
        isr_uses_fromisr: set[str] = set()
        _ISR_CB_PREFIX = re.compile(r"^(?:HAL_|EXTI|TIM|USART|UART|LPUART|DMA|SPI|I2C|CAN|FDCAN|ADC|RTC)")
        for sp in functions:
            fname = sp["name"]
            is_isr_ctx = fname.endswith("_IRQHandler") or (fname.endswith("Callback") and bool(_ISR_CB_PREFIX.match(fname)))
            if not is_isr_ctx:
                continue
            body_lines = scan_lines[sp["line_start"] - 1:sp["line_end"]]
            for rel_i, ln in enumerate(body_lines):
                abs_ln = sp["line_start"] + rel_i
                if abs_ln in disabled_lines:
                    continue
                m_non = _RTOS_NON_FROMISR_RE.search(ln)
                if m_non:
                    rtos_hazards.append({
                        "issue": "non_fromisr_api_in_isr",
                        "api": m_non.group(1),
                        "function": fname,
                        "source": _source_anchor(evidence_id, file_name, abs_ln, abs_ln, function=fname),
                    })
                if _RTOS_FROMISR_RE.search(ln):
                    isr_uses_fromisr.add(fname)
        isr_fromisr_functions = sorted(isr_uses_fromisr)

        if isinstance(max_sys_prio, int) and max_sys_prio > 0 and isr_uses_fromisr:
            for np_rec in nvic_priorities:
                pre = np_rec.get("preempt")
                if not isinstance(pre, int) or pre >= max_sys_prio:
                    continue
                irq_base = re.sub(r"_?IRQn$", "", str(np_rec.get("irq") or ""), flags=re.I).lower()
                matched_isr = next(
                    (fn for fn in isr_uses_fromisr if irq_base and irq_base in fn.lower()),
                    None,
                )
                if matched_isr:
                    rtos_hazards.append({
                        "issue": "isr_priority_above_max_syscall",
                        "irq": np_rec["irq"],
                        "preempt": pre,
                        "max_syscall_priority": max_sys_prio,
                        "isr_function": matched_isr,
                        "source": np_rec["source"],
                    })

        # Binary semaphore used with portMAX_DELAY (priority inversion risk when runtime shows deadlock/WDT)
        if re.search(r"\bxSemaphoreCreateBinary\s*\(", scan_code) and re.search(r"\bxSemaphoreTake\s*\([^)]*portMAX_DELAY", scan_code):
            m_bin = re.search(r"\bxSemaphoreCreateBinary\s*\(", scan_code)
            if m_bin:
                ln_no = _line_of_offset(scan_code, m_bin.start())
                if ln_no not in disabled_lines:
                    rtos_hazards.append({
                        "issue": "binary_semaphore_without_priority_inheritance",
                        "source": _source_anchor(evidence_id, file_name, ln_no, function=_enclosing_function(functions, ln_no)),
                    })

        # 2) Bootloader -> App VTOR writes and jump hazards
        for m in _SCB_VTOR_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            rhs = m.group(1).strip()
            fn_name = _enclosing_function(functions, line_no)
            # Support FLASH_BASE | VECT_TAB_OFFSET or direct literal
            val_int = None
            res_tag = "unresolved"
            if "|" in rhs or "+" in rhs:
                parts = re.split(r"[|+]", rhs)
                acc = 0
                ok = True
                for p in parts:
                    pv, _ = _resolve_int_expr(p.strip(), define_map)
                    if pv is None:
                        if p.strip() == "FLASH_BASE":
                            pv = 0x08000000
                        else:
                            ok = False
                            break
                    acc = (acc | pv) if "|" in rhs else (acc + pv)
                if ok:
                    val_int = acc
                    res_tag = "resolved"
            else:
                val_int, res_tag = _resolve_int_expr(rhs, define_map)
            bootloader_vtor["vtor_writes"].append({
                "raw": rhs,
                "value": val_int,
                "hex": f"0x{val_int:08X}" if isinstance(val_int, int) else None,
                "resolution": "conditional" if line_no in cond_lines else res_tag,
                "source": _source_anchor(evidence_id, file_name, line_no, function=fn_name),
            })

        for m in _SET_MSP_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            fn_name = _enclosing_function(functions, line_no)
            sp = next((s for s in functions if s["name"] == fn_name), None)
            src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
            bootloader_vtor["jump_sites"].append({"function": fn_name, "msp_expr": m.group(1).strip(), "source": src})
            if sp:
                # Inspect strictly BEFORE __set_MSP(msp), and require BOTH IRQ disable and SysTick stop
                fn_body_before = "\n".join(scan_lines[sp["line_start"] - 1:max(sp["line_start"] - 1, line_no - 1)])
                has_dis_irq = bool(re.search(r"__disable_irq\s*\(|__set_PRIMASK\s*\(\s*1", fn_body_before))
                has_systick_off = bool(re.search(r"SysTick\s*->\s*CTRL\s*=\s*0|HAL_SuspendTick\s*\(|HAL_DeInit\s*\(", fn_body_before))
                if not has_dis_irq or not has_systick_off:
                    missing_steps = []
                    if not has_dis_irq:
                        missing_steps.append("disable_irq")
                    if not has_systick_off:
                        missing_steps.append("stop_systick")
                    bootloader_vtor["hazards"].append({
                        "issue": "bootloader_jump_without_irq_systick_disable",
                        "function": fn_name,
                        "missing": missing_steps,
                        "source": _source_anchor(evidence_id, file_name, sp["line_start"], sp["line_end"], function=fn_name),
                    })

        # 3) State-machine hazards: non-volatile ISR-shared flag polled in unbounded while loop
        isr_assigned_vars: dict[str, dict] = {}
        for sp in functions:
            if not (sp["name"].endswith("_IRQHandler") or sp["name"].endswith("Callback")):
                continue
            for rel_i, ln in enumerate(scan_lines[sp["line_start"] - 1:sp["line_end"]]):
                abs_ln = sp["line_start"] + rel_i
                if abs_ln in disabled_lines:
                    continue
                for am in re.finditer(r"\b([A-Za-z_]\w*(?:flag|ready|done|complete|cplt|state|rx|tx)\w*)\s*=\s*(?:1|true|[A-Z0-9_]+)\s*;", ln, re.I):
                    var = am.group(1)
                    isr_assigned_vars.setdefault(var, {
                        "function": sp["name"],
                        "source": _source_anchor(evidence_id, file_name, abs_ln, function=sp["name"]),
                    })
        for var, info in isr_assigned_vars.items():
            # Check if declared non-volatile in this file and polled in a while-wait loop
            is_vol = bool(re.search(rf"\bvolatile\b[^;\n]*\b{re.escape(var)}\b", scan_code))
            decl_m = re.search(rf"^\s*(?:static\s+)?(?:u?int\d+_t|bool|int|uint8_t|char)\s+{re.escape(var)}\b", scan_code, re.M)
            wait_m = re.search(rf"\bwhile\s*\(\s*(?:!\s*{re.escape(var)}|{re.escape(var)}\s*==\s*(?:0|false))\s*\)", scan_code)
            if wait_m:
                w_ln = _line_of_offset(scan_code, wait_m.start())
                if w_ln not in disabled_lines:
                    w_fn = _enclosing_function(functions, w_ln)
                    if decl_m and not is_vol:
                        state_machine_hazards.append({
                            "issue": "missing_volatile_isr_flag",
                            "variable": var,
                            "isr_function": info["function"],
                            "wait_function": w_fn,
                            "source": _source_anchor(evidence_id, file_name, w_ln, function=w_fn),
                        })
                    else:
                        state_machine_hazards.append({
                            "issue": "unbounded_while_wait_loop",
                            "variable": var,
                            "wait_function": w_fn,
                            "source": _source_anchor(evidence_id, file_name, w_ln, function=w_fn),
                        })

        # 4) Flash / EEPROM write-timing & per-function unlock hazards
        for m in _FLASH_OP_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            api = m.group(1)
            fn_name = _enclosing_function(functions, line_no)
            src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
            flash_eeprom_ops.append({"api": api, "source": src})
            if api in ("HAL_FLASH_Program", "HAL_FLASHEx_Erase"):
                sp_fl = next((s for s in functions if s["name"] == fn_name), None)
                if sp_fl:
                    before_op = "\n".join(scan_lines[sp_fl["line_start"] - 1:max(sp_fl["line_start"] - 1, line_no - 1)])
                    unlocked_here = bool(re.search(r"\bHAL_FLASH_Unlock\s*\(", before_op))
                else:
                    unlocked_here = bool(re.search(r"\bHAL_FLASH_Unlock\s*\(", scan_code[:m.start()]))
                if not unlocked_here:
                    flash_eeprom_hazards.append({
                        "issue": "flash_write_without_unlock",
                        "api": api,
                        "source": src,
                    })

        # Consecutive EEPROM HAL_I2C_Mem_Write on same instance & device address without t_WR wait BETWEEN them
        mem_writes = [c for c in i2c_calls if c.get("api") == "HAL_I2C_Mem_Write"]
        for mw in mem_writes:
            ln0 = mw["source"]["line_start"]
            fn0 = mw["source"].get("function")
            mw_inst = mw.get("instance")
            mw_addr = mw.get("address_expr")
            sp = next((s for s in functions if s["name"] == fn0), None)
            if not sp:
                continue
            next_same_dev = next(
                (c2 for c2 in i2c_calls
                 if c2.get("api") in ("HAL_I2C_Mem_Write", "HAL_I2C_Mem_Read")
                 and c2["source"].get("function") == fn0
                 and c2["source"]["line_start"] > ln0
                 and (c2["source"]["line_start"] - ln0) <= 12
                 and c2.get("instance") == mw_inst
                 and c2.get("address_expr") == mw_addr),
                None,
            )
            if not next_same_dev:
                continue
            between_lines = scan_lines[ln0:next_same_dev["source"]["line_start"] - 1]
            between_txt = "\n".join(between_lines)
            if not re.search(r"\b(?:HAL_Delay|osDelay|vTaskDelay|HAL_I2C_IsDeviceReady)\s*\(", between_txt):
                flash_eeprom_hazards.append({
                    "issue": "eeprom_write_missing_twr_wait",
                    "instance": mw_inst or "I2C1",
                    "address": mw_addr,
                    "source": mw["source"],
                })

        # 5) CAN configs & hazards (strict CAN handle/filter match; never pollute with TIM/UART!)
        for m in _CAN_FIELD_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            handle = m.group(1) or m.group(4)
            field_k = m.group(2) or m.group(5)
            val_raw = m.group(3) or m.group(6)
            fn_name = _enclosing_function(functions, line_no)
            inst = can_instance_label(handle) or can_instance_label(fn_name)
            if not inst:
                # Filter structs (sFilter.FilterActivation) bind to enclosing CAN init or single CAN instance
                inst = can_instance_label(fn_name) or (next(iter(can_configs)) if len(can_configs) == 1 else "CAN1")
            int_v, r_stat = _resolve_int_expr(val_raw, define_map)
            src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
            can_configs.setdefault(inst, {"instance": inst})[field_k] = {
                "value": int_v if int_v is not None else val_raw,
                "raw": val_raw,
                "source": src,
                "resolution": "conditional" if line_no in cond_lines else r_stat,
            }
            if field_k == "Mode" and "LOOPBACK" in val_raw.upper():
                can_hazards.append({
                    "issue": "can_loopback_mode_active",
                    "instance": inst, "mode": val_raw, "source": src,
                })
            elif field_k == "FilterActivation" and val_raw.upper() in ("DISABLE", "CAN_FILTER_DISABLE", "0"):
                can_hazards.append({
                    "issue": "can_filter_disabled",
                    "instance": inst, "source": src,
                })

        # 6) RS485 DE-pin premature deassert after async HAL_UART_Transmit_DMA/_IT
        for m in _HAL_UART_ASYNC_TX_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            api, handle = m.group(1), m.group(2)
            fn_name = _enclosing_function(functions, line_no)
            inst = uart_instance_label(handle) or uart_instance_label(fn_name)
            tail_end = min(len(scan_code), m.end() + 260)
            tail = scan_code[m.end():tail_end]
            brace_stop = tail.find("}")
            if brace_stop != -1:
                tail = tail[:brace_stop]
            de_m = _GPIO_DE_LOW_RE.search(tail)
            if de_m and not re.search(r"\bwhile\s*\(|\bUART_FLAG_TC\b|\bHAL_UART_GetState\b|\bTC\b", tail[:de_m.start()]):
                pin_txt = f"{de_m.group(1)} {de_m.group(2)}"
                if _RS485_PIN_HINT_RE.search(pin_txt):
                    de_line = _line_of_offset(scan_code, m.end() + de_m.start())
                    if de_line not in disabled_lines:
                        rs485_hazards.append({
                            "issue": "rs485_de_deassert_before_tc",
                            "instance": inst,
                            "api": api,
                            "de_port": de_m.group(1).strip(),
                            "de_pin": de_m.group(2).strip(),
                            "resolution": "conditional" if line_no in cond_lines else "literal",
                            "source": _source_anchor(evidence_id, file_name, line_no, de_line, function=fn_name),
                        })

        # 7) USB init & 48 MHz clock checks
        m_usb_init = re.search(r"\b(MX_USB_DEVICE_Init|HAL_PCD_Init|tud_init)\s*\(", scan_code)
        if m_usb_init:
            ln_no = _line_of_offset(scan_code, m_usb_init.start())
            if ln_no not in disabled_lines:
                usb_config["init_call"] = {
                    "api": m_usb_init.group(1),
                    "source": _source_anchor(evidence_id, file_name, ln_no, function=_enclosing_function(functions, ln_no)),
                }
        for m in re.finditer(r"\b(RCC_USBCLKSOURCE_[A-Za-z0-9_]+)\b", scan_code):
            ln_no = _line_of_offset(scan_code, m.start())
            if ln_no not in disabled_lines:
                usb_config["clock_source"] = {
                    "value": m.group(1),
                    "source": _source_anchor(evidence_id, file_name, ln_no, function=_enclosing_function(functions, ln_no)),
                }

        # 8) Multi-MCU extractors: Arduino Serial.begin / SPISettings & ESP-IDF uart/spi/i2c/twai/strapping
        for m in _ARDUINO_SERIAL_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            ser_name, baud_expr = m.group(1), m.group(2).strip()
            int_v, r_stat = _resolve_int_expr(baud_expr, define_map)
            if int_v is not None:
                # Preserve distinct Arduino Serial vs Serial1/Serial2/Serial3 instances
                inst = "USART0" if ser_name == "Serial" else f"USART{ser_name[-1]}"
                src = _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no))
                uarts.setdefault(inst, {"instance": inst}).update({
                    "baud": int_v, "baud_source": src,
                    "resolution": "conditional" if line_no in cond_lines else r_stat,
                })
                baud.append({"key": f"{ser_name}.begin", "baud": int_v, "instance": inst, "source": src, "resolution": r_stat})

        for m in _ARDUINO_SPI_SETTINGS_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            mode_n = int(m.group(3)[-1])
            src = _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no))
            ctx_spi = scan_code[max(0, m.start() - 40):m.start()]
            s_inst = spi_instance_label(ctx_spi) or "SPI1"
            spi_configs.setdefault(s_inst, {"instance": s_inst}).update({
                "spi_mode": mode_n, "cpol": mode_n >> 1, "cpha": mode_n & 1,
                "CLKPolarity": {"value": "HIGH" if (mode_n >> 1) else "LOW", "source": src, "resolution": "literal"},
                "CLKPhase": {"value": "2EDGE" if (mode_n & 1) else "1EDGE", "source": src, "resolution": "literal"},
            })

        if platform == "esp_idf" or "uart_config_t" in scan_code:
            for m in _ESP_UART_BAUD_RE.finditer(scan_code):
                line_no = _line_of_offset(scan_code, m.start())
                if line_no in disabled_lines:
                    continue
                int_v, r_stat = _resolve_int_expr(m.group(1).strip(), define_map)
                if int_v is not None:
                    fn_name = _enclosing_function(functions, line_no)
                    tail = scan_code[m.end():min(len(scan_code), m.end() + 400)]
                    inst = uart_instance_label(tail) or uart_instance_label(fn_name)
                    src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
                    if inst:
                        uarts.setdefault(inst, {"instance": inst}).update({
                            "baud": int_v, "baud_source": src,
                            "resolution": "conditional" if line_no in cond_lines else r_stat,
                        })
                    b_rec = {"key": "uart_config_t.baud_rate", "baud": int_v, "source": src, "resolution": r_stat}
                    if inst:
                        b_rec["instance"] = inst
                    baud.append(b_rec)
            if "spi_device_interface_config_t" in scan_code:
                for m in _ESP_SPI_MODE_RE.finditer(scan_code):
                    line_no = _line_of_offset(scan_code, m.start())
                    if line_no in disabled_lines:
                        continue
                    mode_n = int(m.group(1))
                    fn_name = _enclosing_function(functions, line_no)
                    src = _source_anchor(evidence_id, file_name, line_no, function=fn_name)
                    ctx_esp_spi = scan_code[max(0, m.start() - 120):min(len(scan_code), m.end() + 300)]
                    s_inst = spi_instance_label(ctx_esp_spi) or spi_instance_label(fn_name) or "SPI2"
                    spi_configs.setdefault(s_inst, {"instance": s_inst}).update({
                        "spi_mode": mode_n, "cpol": mode_n >> 1, "cpha": mode_n & 1,
                        "CLKPolarity": {"value": "HIGH" if (mode_n >> 1) else "LOW", "source": src, "resolution": "literal"},
                        "CLKPhase": {"value": "2EDGE" if (mode_n & 1) else "1EDGE", "source": src, "resolution": "literal"},
                    })
            # ESP-IDF v5 I2C master device config (7-bit address aware, resolves bus instance if present)
            if "i2c_device_config_t" in scan_code or "i2c_master_bus_add_device" in scan_code:
                for m in _ESP_I2C_V5_ADDR_RE.finditer(scan_code):
                    line_no = _line_of_offset(scan_code, m.start())
                    if line_no in disabled_lines:
                        continue
                    addr_expr = m.group(1).strip()
                    raw_val, r_stat = _resolve_int_expr(addr_expr, define_map)
                    ctx_i2c = scan_code[max(0, m.start() - 200):min(len(scan_code), m.end() + 200)]
                    i2c_calls.append({
                        "api": "i2c_master_bus_add_device",
                        "api_address_format": "7bit",
                        "instance": i2c_instance_label(ctx_i2c),
                        "address_expr": addr_expr,
                        "address_arg": raw_val,
                        "address_arg_hex": f"0x{raw_val:02X}" if raw_val is not None else None,
                        "has_left_shift": "<<" in addr_expr,
                        "expected_wire_7bit": f"0x{raw_val:02X}" if raw_val is not None else None,
                        "resolution": "conditional" if line_no in cond_lines else r_stat,
                        "source": _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no)),
                    })
            # ESP32 TWAI (CAN) timing & distinct non-normal modes (never falsely called internal loopback!)
            for m in _ESP_TWAI_TIMING_RE.finditer(scan_code):
                line_no = _line_of_offset(scan_code, m.start())
                if line_no in disabled_lines:
                    continue
                bps = int(m.group(1)) * 1000 if m.group(1) else int(m.group(2)) * 1_000_000
                src = _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no))
                can_configs.setdefault("CAN1", {"instance": "CAN1"})["bitrate_bps"] = {
                    "value": bps, "source": src, "resolution": "conditional" if line_no in cond_lines else "literal",
                }
            for m in _ESP_TWAI_MODE_RE.finditer(scan_code):
                line_no = _line_of_offset(scan_code, m.start())
                if line_no in disabled_lines:
                    continue
                mode_tok = m.group(1)
                issue_k = "can_listen_only_mode" if mode_tok == "TWAI_MODE_LISTEN_ONLY" else "can_no_ack_mode"
                can_hazards.append({
                    "issue": issue_k,
                    "instance": "CAN1",
                    "mode": mode_tok,
                    "platform": "esp_idf",
                    "source": _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no)),
                })
            # Variant-aware ESP32 / S3 / C3 / C6 Strapping pin conflict checks
            low_all = f"{file_name} {code}".lower()
            if "esp32s3" in low_all or "esp32_s3" in low_all:
                esp_variant = "esp32s3"
                strap_map = {
                    0: "GPIO0 决定 ESP32-S3 启动模式（上电拉低会误进下载模式）",
                    3: "GPIO3 决定 ESP32-S3 JTAG 信号源选择",
                    45: "GPIO45 决定 ESP32-S3 VDD_SPI 电压（上电拉高会切至 1.8V 导致 3.3V Flash 无法启动）",
                    46: "GPIO46 参与 ESP32-S3 启动模式与 ROM 日志控制",
                }
            elif "esp32c3" in low_all or "esp32_c3" in low_all:
                esp_variant = "esp32c3"
                strap_map = {
                    2: "GPIO2 参与 ESP32-C3 启动模式判定（须保持高电平正常 SPI Boot）",
                    8: "GPIO8 控制 ESP32-C3 ROM 启动日志与下载模式条件",
                    9: "GPIO9 决定 ESP32-C3 启动模式（上电拉低会误进下载模式）",
                }
            elif "esp32c6" in low_all or "esp32_c6" in low_all:
                esp_variant = "esp32c6"
                strap_map = {
                    8: "GPIO8 参与 ESP32-C6 启动模式判定",
                    9: "GPIO9 决定 ESP32-C6 启动模式（上电拉低会误进下载模式）",
                    15: "GPIO15 参与 ESP32-C6 JTAG/SDIO 启动配置",
                }
            elif re.search(r"\besp32\b(?!-?[sc]\d)", low_all):
                esp_variant = "esp32"
                strap_map = {
                    0: "GPIO0 决定经典 ESP32 启动模式（上电拉低会误进下载模式）",
                    2: "GPIO2 参与经典 ESP32 启动模式判定（下载时须保持低电平或浮空）",
                    12: "GPIO12（MTDI）决定经典 ESP32 内部 Flash 供电电压（上电拉高会切到 1.8V 导致 3.3V Flash 无法启动）",
                    15: "GPIO15（MTDO）控制经典 ESP32 ROM 启动日志与 SDIO 时序",
                }
            else:
                esp_variant = "unknown"
                strap_map = {
                    0: "GPIO0 在经典 ESP32/S3 上决定启动模式（具体以芯片型号为准）",
                    2: "GPIO2 在经典 ESP32/C3 上参与启动模式判定（具体以芯片型号为准）",
                    9: "GPIO9 在 ESP32-C3/C6 上决定启动模式（具体以芯片型号为准）",
                    12: "GPIO12（MTDI）在经典 ESP32 上决定 Flash 供电电压（具体以芯片型号为准）",
                    45: "GPIO45 在 ESP32-S3 上决定 VDD_SPI 电压（具体以芯片型号为准）",
                    46: "GPIO46 在 ESP32-S3 上参与启动模式控制（具体以芯片型号为准）",
                }
            seen_strap: set[int] = set()
            for m in _ESP_GPIO_PIN_RE.finditer(scan_code):
                line_no = _line_of_offset(scan_code, m.start())
                if line_no in disabled_lines:
                    continue
                gnum = int(m.group(1) or m.group(2))
                if gnum in strap_map and gnum not in seen_strap:
                    ctx_window = scan_code[max(0, m.start() - 120):min(len(scan_code), m.end() + 260)]
                    if re.search(r"\b(?:gpio_config|gpio_set_direction|gpio_set_pull_mode|pull_up_en|pull_down_en|GPIO_PULLUP_ENABLE|GPIO_PULLDOWN_ENABLE|pin_bit_mask)\b", ctx_window):
                        seen_strap.add(gnum)
                        esp32_strapping_hazards.append({
                            "pin": f"GPIO_NUM_{gnum}",
                            "gpio_num": gnum,
                            "variant": esp_variant,
                            "risk": strap_map[gnum],
                            "source": _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no)),
                        })

        # STM32 LL library UART baud & RCC clock enables
        for m in _LL_USART_BAUD_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no in disabled_lines:
                continue
            inst = uart_instance_label(m.group(1))
            int_v, r_stat = _resolve_int_expr(m.group(2).strip(), define_map)
            if inst and int_v is not None:
                src = _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no))
                uarts.setdefault(inst, {"instance": inst}).update({
                    "baud": int_v, "baud_source": src,
                    "resolution": "conditional" if line_no in cond_lines else r_stat,
                })
                baud.append({"key": f"LL_USART_SetBaudRate({inst})", "baud": int_v, "instance": inst, "source": src, "resolution": r_stat})
        for m in _LL_CLK_EN_RE.finditer(scan_code):
            line_no = _line_of_offset(scan_code, m.start())
            if line_no not in disabled_lines:
                rcc_enabled.append({
                    "peripheral": m.group(1),
                    "source": _source_anchor(evidence_id, file_name, line_no, function=_enclosing_function(functions, line_no)),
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

    # Compute STM32F1 (PLLMUL) or STM32F4/F7/H7/G4 (PLLM/PLLN/PLLP/PLLQ/PLLR) SYSCLK & USB 48 MHz estimate
    if "sysclk_hz" not in clock_params and "hse_hz" in clock_params and "PLL.PLLMUL" in clock_params:
        mul_m = re.search(r"RCC_PLL_MUL(\d+)", str(clock_params["PLL.PLLMUL"]["value"]))
        if mul_m:
            est = clock_params["hse_hz"]["value"] * int(mul_m.group(1))
            clock_params["sysclk_hz_estimated"] = {
                "value": est,
                "source": clock_params["PLL.PLLMUL"]["source"],
                "resolution": "resolved",
            }
    elif "PLL.PLLM" in clock_params and "PLL.PLLN" in clock_params:
        def _pll_div(key_name: str) -> int | None:
            raw_v = str((clock_params.get(key_name) or {}).get("value") or "")
            m_d = re.search(r"(?:DIV)?(\d+)$", raw_v)
            return int(m_d.group(1)) if m_d and int(m_d.group(1)) > 0 else None

        pllm = _pll_div("PLL.PLLM")
        plln = _pll_div("PLL.PLLN")
        pllp = _pll_div("PLL.PLLP")
        pllq = _pll_div("PLL.PLLQ")
        pllr = _pll_div("PLL.PLLR")
        pll_src = str((clock_params.get("PLL.PLLSource") or {}).get("value") or "").upper()
        sysclk_src = str((clock_params.get("SYSCLKSource") or clock_params.get("sysclk_source") or {}).get("value") or "").upper()
        low_stm = f"{file_name} {code}".lower()
        is_h7 = "stm32h7" in low_stm
        is_pllr_series = any(s in low_stm for s in ("stm32g4", "stm32l4", "stm32u5", "stm32g0"))
        is_pllp_series = any(s in low_stm for s in ("stm32f4", "stm32f7", "stm32h7", "stm32f2"))
        fin_hz = None
        if "HSI" in pll_src:
            fin_hz = (clock_params.get("hsi_hz") or {}).get("value") or (64_000_000 if is_h7 else 16_000_000)
        elif "hse_hz" in clock_params:
            fin_hz = clock_params["hse_hz"]["value"]
        if isinstance(fin_hz, int) and fin_hz > 0 and pllm and plln:
            vco_hz = (fin_hz / pllm) * plln
            # Select PLLR for G4/L4/U5 or when only PLLR is given; PLLP for F4/F7/H7 or when only PLLP is given
            sys_div = None
            if pllp and not pllr:
                sys_div = pllp
            elif pllr and not pllp:
                sys_div = pllr
            elif pllp and pllr:
                sys_div = pllr if is_pllr_series else (pllp if is_pllp_series else None)
            if sys_div and "sysclk_hz" not in clock_params and (not sysclk_src or "PLL" in sysclk_src):
                clock_params["sysclk_hz_estimated"] = {
                    "value": round(vco_hz / sys_div),
                    "source": clock_params["PLL.PLLN"]["source"],
                    "resolution": "resolved",
                }
            usb_src_s = str((usb_config.get("clock_source") or {}).get("value") or "").upper()
            if pllq and "usb_clk_hz" not in usb_config and "HSI48" not in usb_src_s:
                usb_config["usb_clk_hz"] = {
                    "value": round(vco_hz / pllq),
                    "source": clock_params["PLL.PLLQ"]["source"],
                    "resolution": "resolved",
                }

    # Derive CAN nominal bit-time TQ & estimated bitrate (when APB1 clock is known)
    apb1_v = (clock_params.get("apb1_hz") or {}).get("value")
    for c_inst, ccfg in can_configs.items():
        presc = (ccfg.get("Prescaler") or ccfg.get("NominalPrescaler") or {}).get("value")
        bs1_raw = str((ccfg.get("TimeSeg1") or ccfg.get("NominalTimeSeg1") or {}).get("value") or "")
        bs2_raw = str((ccfg.get("TimeSeg2") or ccfg.get("NominalTimeSeg2") or {}).get("value") or "")
        bs1_m = re.search(r"(\d+)\s*TQ\b|^(\d+)$", bs1_raw, re.I)
        bs2_m = re.search(r"(\d+)\s*TQ\b|^(\d+)$", bs2_raw, re.I)
        if isinstance(presc, int) and presc > 0 and bs1_m and bs2_m:
            bs1 = int(bs1_m.group(1) or bs1_m.group(2))
            bs2 = int(bs2_m.group(1) or bs2_m.group(2))
            tq_total = 1 + bs1 + bs2
            ccfg["tq_total"] = tq_total
            ccfg["prescaler_int"] = presc
            if isinstance(apb1_v, int) and apb1_v > 0:
                ccfg["estimated_bitrate_bps"] = round(apb1_v / (presc * tq_total), 1)

    # Derive STM32F1 USB clock when SYSCLK + USB prescaler source are known
    if "usb_clk_hz" not in usb_config and "clock_source" in usb_config:
        sysclk_v = (clock_params.get("sysclk_hz") or clock_params.get("sysclk_hz_estimated") or {}).get("value")
        src_s = str(usb_config["clock_source"].get("value") or "").upper()
        if isinstance(sysclk_v, int) and sysclk_v > 0:
            if "PLL_DIV1_5" in src_s:
                usb_config["usb_clk_hz"] = {"value": round(sysclk_v / 1.5), "source": usb_config["clock_source"]["source"], "resolution": "resolved"}
            elif src_s.endswith("_PLL") or "PLL_DIV1" in src_s:
                usb_config["usb_clk_hz"] = {"value": sysclk_v, "source": usb_config["clock_source"]["source"], "resolution": "resolved"}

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
        "platform": platform,
        "total_lines": total_lines,
        "truncated": truncated,
        "functions": functions[:80],
        "all_function_names": [sp["name"] for sp in functions[:2000]],
        "isr_fromisr_functions": isr_fromisr_functions,
        "pins": records,
        "gpio_details": gpio_details[:60],
        "baud": baud,
        "header_notes": list(dict.fromkeys(headers.notes))[:8] if headers else [],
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
        "linker_regions": linker_regions[:20],
        "bootloader_vtor": bootloader_vtor,
        "rtos_config": rtos_config,
        "rtos_tasks": rtos_tasks[:30],
        "rtos_hazards": rtos_hazards[:20],
        "state_machine_hazards": state_machine_hazards[:20],
        "flash_eeprom_ops": flash_eeprom_ops[:30],
        "flash_eeprom_hazards": flash_eeprom_hazards[:20],
        "can_configs": can_configs,
        "can_hazards": can_hazards[:20],
        "rs485_hazards": rs485_hazards[:20],
        "usb_config": usb_config,
        "esp32_strapping_hazards": esp32_strapping_hazards[:20],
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
