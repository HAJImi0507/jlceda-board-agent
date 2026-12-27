"""Bounded, read-only ELF32 symbol and DWARF line tables for embedded fault reports.

We only need address intervals. Never execute a user binary, follow a path in it,
expand compressed sections or expose the binary or its build directories to a model.
References: System V ABI ELF §3, §5, Arm AAELF32 §5.5 and DWARF 5 §6.2.
"""
from __future__ import annotations

import hashlib
from pathlib import PurePosixPath
import struct

MACHINES = {40: "Arm", 243: "RISC-V"}
MAX_ENTRIES = 200_000
MAX_UNITS = 4096


class DebugFormatError(ValueError):
    """A file or a debug unit cannot be interpreted without guessing."""


def _require(ok, reason="数据截断或节区越界"):
    if not ok:
        raise DebugFormatError(reason)


def _leaf(path):
    return PurePosixPath(path.replace("\\", "/")).name[:160]


class _Reader:
    def __init__(self, blob, start=0, end=None):
        self.data = blob
        self.pos = start
        self.end = len(blob) if end is None else end
        _require(0 <= start <= self.end <= len(blob))

    def take(self, length):
        start = self.pos
        _require(0 <= length <= self.end - start)
        self.pos += length
        return self.data[start:self.pos]

    def uint(self, length=1):
        return int.from_bytes(self.take(length), "little")

    def leb(self, signed=False):
        result = 0
        for shift in range(0, 70, 7):
            byte = self.uint()
            result |= (byte & 127) << shift
            if byte < 128:
                return result - (1 << (shift + 7)) if signed and byte & 64 else result
        raise DebugFormatError("整数编码过长")

    def string(self):
        stop = self.data.find(b"\0", self.pos, min(self.pos + 4096, self.end))
        _require(stop >= 0, "字符串表无效")
        value = self.take(stop - self.pos).decode("utf-8", "replace")
        self.pos += 1
        return value


def _path_table(header, strings):
    """DWARF 5 directory and file entries. Discard directories after reading."""
    formats = [(header.leb(), header.leb()) for _ in range(header.uint())]
    count = header.leb()
    _require(count <= 8192 and len(formats) <= 16 and (not count or formats), "行表条目过多")
    files = []
    fixed = {0x0b: 1, 0x05: 2, 0x06: 4, 0x07: 8, 0x1e: 16}
    for _ in range(count):
        path = ""
        for content, form in formats:
            if form == 8:
                v = header.string()
            elif form in (0x1f, 0x0e):
                v = _Reader(strings.get(form, b""), header.uint(4)).string()
            elif form == 0x0f:
                v = header.leb()
            elif form in fixed:
                v = header.uint(fixed[form])
            else:
                raise DebugFormatError(f"未支持的 DWARF 表单 0x{form:X}")
            if content == 1 and isinstance(v, str):
                path = _leaf(v)
        files.append(path)
    return files


def _old_file(reader):
    name = reader.string()
    if name:
        for _ in range(3):
            reader.leb()
    return _leaf(name)


def _line_program(reader, strings, budget):
    version = reader.uint(2)
    _require(2 <= version <= 5, "仅支持 DWARF 2 至 5")
    if version == 5:
        _require((reader.uint(), reader.uint()) == (4, 0), "仅支持 32 位非分段行表")
    header = _Reader(reader.take(reader.uint(4)))
    step = header.uint()
    if version >= 4:
        _require(header.uint() == 1, "暂不支持并行指令行表")
    header.uint()  # default_is_stmt does not change source coordinates.
    base = int.from_bytes(header.take(1), "little", signed=True)
    span, first_special = header.uint(), header.uint()
    _require(step and span and first_special, "行表指令参数无效")
    arity = [0, *header.take(first_special - 1)]
    if version == 5:
        _path_table(header, strings)
        files = _path_table(header, strings)
    else:
        while header.string():
            pass
        files = [""]
        while True:
            name = _old_file(header)
            if not name:
                break
            files.append(name)
            _require(len(files) <= 8192)
    _require(header.pos == header.end, "行表头长度不一致")
    pc, line, file, column = 0, 1, 1, 0
    last = None
    rows = []
    while reader.pos < reader.end:
        budget[0] -= 1
        _require(budget[0] >= 0, "行表解析超过上限")
        code = reader.uint()
        end = False
        if not code:
            ext = _Reader(reader.take(reader.leb()))
            extended = ext.uint()
            if extended == 1:  # end_sequence
                end = True
            elif extended == 2:
                pc = ext.uint(4)
                _require(ext.pos == ext.end)
                continue
            elif extended == 3 and version < 5:
                files.append(_old_file(ext))
                _require(len(files) <= 8192)
                continue
            elif extended == 4:
                continue  # discriminator
            else:
                raise DebugFormatError("不支持的扩展行表指令")
        elif code >= first_special:
            advance, delta = divmod(code - first_special, span)
            pc += step * advance
            line += base + delta
        elif code != 1:  # DW_LNS_copy and special opcodes emit a row.
            if code == 2:
                pc += step * reader.leb()
            elif code == 3:
                line += reader.leb(signed=True)
            elif code == 4:
                file = reader.leb()
            elif code == 5:
                column = reader.leb()
            elif code == 8:
                pc += step * ((255 - first_special) // span)
            elif code == 9:
                pc += reader.uint(2)
            else:
                _require(arity[code] <= 8)
                for _ in range(arity[code]):
                    reader.leb()
            continue
        _require(pc <= 0xffffffff and (not last or last[0] <= pc), "行表地址次序异常")
        if last and last[0] < pc and last[1]:
            rows.append((last[0], pc, *last[1:]))
        if end:
            pc, line, file, column = 0, 1, 1, 0
            last = None
        else:
            valid = 0 < line <= 100_000_000 and 0 <= file < len(files)
            last = (pc, files[file] if valid else "", line, column)
    _require(last is None, "缺少行表结束标记")
    return rows


def _line_tables(blob, strings):
    reader = _Reader(blob)
    budget = [1_000_000]
    rows = []
    for _ in range(MAX_UNITS):
        if reader.pos == reader.end:
            return rows
        length = reader.uint(4)
        _require(0 < length < 0xfffffff0, "不支持空行表或 DWARF64")
        unit = _Reader(reader.take(length))
        rows.extend(_line_program(unit, strings, budget))
        _require(len(rows) <= MAX_ENTRIES, "行表过大")
    raise DebugFormatError("行表单元过多")


def _build_id(note):
    if not note:
        return ""
    r = _Reader(note)
    namesz, descsz, kind = r.uint(4), r.uint(4), r.uint(4)
    if namesz == 4 and kind == 3 and r.take(4) == b"GNU\0" and 4 <= descsz <= 64:
        return r.take(descsz).hex()
    return ""


def parse_debug_image(evidence_id, name, raw, sha256=None):
    _require(len(raw) >= 52 and raw[:7] == b"\x7fELF\x01\x01\x01",
             "需要 32 位小端 ELF 或 AXF 文件")
    kind, machine = struct.unpack_from("<HH", raw, 16)
    _require(kind == 2 and machine in MACHINES, "仅支持已链接的 Arm 或 RISC-V 32 位可执行映像")
    offset = struct.unpack_from("<I", raw, 32)[0]
    width, count, names_idx = struct.unpack_from("<HHH", raw, 46)
    _require(width == 40 and 0 < count <= 8192 and 0 < names_idx < count
             and 52 <= offset <= len(raw) - width * count, "节区表不完整或超出解析范围")
    sections = [struct.unpack_from("<10I", raw, offset + width * i) for i in range(count)]

    def content(section):
        start, size = section[4:6]
        _require(section[1] != 8 and start + size <= len(raw))
        return raw[start:start + size]

    names = content(sections[names_idx])
    tables = {}
    for section in sections:
        key = _Reader(names, section[0]).string()
        if key in (".debug_line", ".debug_line_str", ".debug_str", ".symtab",
                   ".isr_vector", ".vectors", ".note.gnu.build-id"):
            _require(key not in tables, "同名节区不唯一")
            tables[key] = section
    symbols, rows, notes = [], [], []
    if ".symtab" in tables:
        table = tables[".symtab"]
        _require(table[1] == 2 and table[9] == 16 and table[5] % 16 == 0
                 and table[5] <= 16 * MAX_ENTRIES and 0 < table[6] < count,
                 "符号表格式不支持或条目过多")
        strings = content(sections[table[6]])
        for index, value, size, info, _, sec in struct.iter_unpack("<IIIBBH", content(table)):
            if info & 15 != 2 or not size or not 0 < sec < count:
                continue
            executable = sections[sec]
            if executable[2] & 6 != 6:  # SHF_ALLOC | SHF_EXECINSTR
                continue
            start = value & ~1 if machine == 40 else value
            if not (executable[3] <= start and start + size <= executable[3] + executable[5]):
                continue
            symbol = _leaf(_Reader(strings, index).string())
            if symbol and not symbol.startswith("$"):
                symbols.append({"name": symbol, "addr": start, "size": size, "addr_hex": f"0x{start:08X}"})
    if not symbols:
        notes.append("没有带有效区间的函数符号，请提供同一构建的未剥离文件。")
    if ".debug_line" in tables and symbols:
        try:
            table = tables[".debug_line"]
            _require(not table[2] & 0x800, "不支持压缩调试节区")
            _require(table[5] <= 12 * 1024 * 1024, "行表大于 12 MiB")
            strings = {form: content(tables[k]) for form, k in
                       ((0x1f, ".debug_line_str"), (0x0e, ".debug_str")) if k in tables}
            rows = _line_tables(content(table), strings)
        except DebugFormatError as exc:
            notes.append(f"无法读取源码行表，保留函数区间。{exc}")
    elif symbols:
        notes.append("未包含未压缩的 .debug_line 行表，仅可定位到函数。")
    vector = tables.get(".isr_vector") or tables.get(".vectors")
    vector_addr = vector[3] if vector and machine == 40 and vector[2] & 2 and vector[5] >= 8 else None
    build_id = _build_id(content(tables[".note.gnu.build-id"])) if ".note.gnu.build-id" in tables else ""
    return {
        "evidence_id": evidence_id, "file": name, "format": "elf32",
        "machine": MACHINES[machine], "gnu_build_id": build_id,
        "sha256": sha256 or hashlib.sha256(raw).hexdigest(),
        "symbols": symbols, "rows": rows, "source_line_available": bool(rows),
        "vector_table_addr": vector_addr,
        "vector_table_addr_hex": f"0x{vector_addr:08X}" if vector_addr is not None else None,
        "notes": notes,
    }
