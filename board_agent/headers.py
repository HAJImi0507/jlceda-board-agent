"""Conservative lookup of scalar macros in explicitly included uploaded headers.

Paths are logical attachment names only. No preprocessor, disk access, system
include search or lookup in unrelated translation units is performed.
"""
from __future__ import annotations

import posixpath
import re

from .firmware import (MAX_FIRMWARE_BYTES, _SECRET_MACRO_RE, _resolve_int_expr,
                       decode_text, strip_comments_preserve_lines)

_DIRECTIVE = re.compile(r'^\s*#\s*(\w+)\b\s*(.*)$')
_INCLUDE = re.compile(r'^"([^"\n]+)"\s*$')
_NAME = re.compile(r"([A-Za-z_]\w*)\b(.*)")
_SCALAR = re.compile(r"[\sA-Za-z0-9_()<>]+")
_IDENTIFIER = re.compile(r"\b[A-Za-z_]\w*\b")


def _directives(raw, is_header):
    code = strip_comments_preserve_lines(decode_text(raw[:MAX_FIRMWARE_BYTES]))
    lines = code.splitlines()
    direct = [(n, match[1], match[2].strip()) for n, line in enumerate(lines, 1)
              if (match := _DIRECTIVE.match(line))]
    # Ignore the outer guard only when it encloses the entire file.
    if is_header and len(direct) >= 3 and direct[0][1] == "ifndef" and direct[-1][1] == "endif":
        guard = direct[0][2]
        if re.fullmatch(r"[A-Za-z_]\w*", guard) and direct[1][1:] == ("define", guard):
            level = 0
            for _, op, _ in direct[1:-1]:
                if op in ("if", "ifdef", "ifndef"):
                    level += 1
                elif op == "endif":
                    level -= 1
                elif op in ("else", "elif") and not level:
                    break
                if level < 0:
                    break
            else:
                if not level:
                    direct = direct[2:-1]
    return direct


class HeaderIndex:
    def __init__(self, items):
        self.entries = {}
        self.parsed = {}
        for eid, item in items.items():
            name = posixpath.normpath(item.get("name", "").replace("\\", "/"))
            if item.get("kind") == "firmware" and name.lower().endswith((".h", ".hpp")):
                self.entries.setdefault(name, []).append((eid, item))

    def _lookup(self, owner, requested):
        requested = requested.replace("\\", "/")
        if requested.startswith("/") or ":" in requested:
            return []
        current = posixpath.normpath(posixpath.join(posixpath.dirname(owner), requested))
        if current in self.entries:
            return self.entries[current]
        if ".." in requested.split("/"):
            return []
        return [pair for path, group in self.entries.items()
                if path == requested or path.endswith("/" + requested) for pair in group]

    def for_file(self, name, raw):
        if not self.entries or not name.lower().endswith((".c", ".cpp", ".ino")):
            return None
        return TranslationUnit(self, name.replace("\\", "/"), raw)


class TranslationUnit:
    def __init__(self, index, name, raw):
        self.index = index
        self.values, self.anchors = {}, {}
        self.tainted, self.visited = set(), set()
        self.notes = []
        self.conflict = False
        self._visit(None, name, _directives(raw, False), 0, 0)

    def _visit(self, eid, name, directives, include_line, depth):
        if depth > 8 or len(self.visited) > 48 or len(directives) > 8192:
            self.conflict = True
            self.notes.append("头文件引用超过静态检查范围，已停止跨文件推断。")
            return
        nesting = 0
        for number, op, tail in directives:
            if op in ("if", "ifdef", "ifndef"):
                nesting += 1
            elif op == "endif":
                nesting = max(0, nesting - 1)
            elif op == "include":
                request = _INCLUDE.fullmatch(tail)
                if not request:
                    continue
                found = self.index._lookup(name, request[1])
                if len(found) > 1:
                    self.notes.append(f"{name} 第 {number} 行引用的 {request[1][:100]} 有多个候选，未自动关联。")
                    self.conflict = True
                    continue
                if not found:
                    continue
                hid, header = found[0]
                if nesting:
                    self.notes.append(f"{name} 第 {number} 行的头文件依赖条件编译，未推定编译分支。")
                    self.conflict = True
                    continue
                if hid in self.visited:
                    continue
                self.visited.add(hid)
                if hid not in self.index.parsed:
                    content = header.get("raw") or b""
                    if len(content) > MAX_FIRMWARE_BYTES:
                        self.conflict = True
                        self.notes.append(f"{hid} 超过固件文本扫描上限，未自动关联。")
                        continue
                    self.index.parsed[hid] = _directives(content, True)
                self._visit(hid, header["name"].replace("\\", "/"), self.index.parsed[hid],
                            include_line or number, depth + 1)
            elif op in ("define", "undef"):
                symbol = _NAME.fullmatch(tail)
                if not symbol:
                    continue
                key, body = symbol[1], symbol[2]
                value = body.strip()
                if (not eid or op == "undef" or nesting or not body.startswith((" ", "\t"))
                        or key in self.anchors or len(value) > 128 or _SECRET_MACRO_RE.search(key)
                        or not _SCALAR.fullmatch(value)):
                    self.tainted.add(key)
                    continue
                self.values[key] = [value]
                self.anchors[key] = (include_line, {"evidence_id": eid, "file": name, "field": key,
                                                  "line_start": number, "line_end": number})

    def resolve(self, expression, line):
        if self.conflict or len(expression) > 128 or not _SCALAR.fullmatch(expression):
            return None, []
        todo = _IDENTIFIER.findall(expression)
        anchors, seen = [], set()
        while todo:
            key = todo.pop()
            if key in seen or re.fullmatch(r"u?int(?:8|16|32|64)_t", key):
                continue
            seen.add(key)
            if key in self.tainted or key not in self.anchors or len(seen) > 4:
                return None, []
            include_line, source = self.anchors[key]
            if include_line >= line:
                return None, []
            anchors.append(source)
            todo.extend(_IDENTIFIER.findall(self.values[key][0]))
        if not anchors:
            return None, []
        value, status = _resolve_int_expr(expression, self.values)
        if value is None or status != "resolved" or not 0 <= value <= 0xffffffff:
            return None, []
        return value, anchors
