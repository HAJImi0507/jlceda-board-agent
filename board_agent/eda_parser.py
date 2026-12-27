"""Unified read-only parser for 嘉立创 EDA sources.

Two on-disk shapes are supported and normalised into one ``BoardIR``:

* **V2 archives** — ``.epro`` / ``.epro2`` (ZIP holding ``project.json``,
  ``PCB/*.epcb``, ``SHEET/<uuid>/*.esch``, ``SYMBOL/*.esym``, ``FOOTPRINT/*.efoo``).
  Records are JSON *arrays* whose meaning depends on the record type.
* **V3/V4 documents** — ``.eprj3`` / ``.esch2`` / ``.epcb2`` and the source text
  streamed by the editor plugin.  Records are JSON *objects* grouped under
  ``DOCHEAD`` markers and carry a revision ``ticket``.

Design rules that the rest of the agent depends on:

* ``component_id`` (``e228``) is the only primary key.  ``(Designator, pin)`` is
  never used as a silently overwritten dictionary key — ambiguous lookups raise
  :class:`AmbiguousDesignator` or return an explicit ``ambiguous_matches`` list.
* Deletions are honoured: an empty body, a JSON ``null`` body and a JSON empty
  string body all remove the record; ``DELETE_DOC`` voids a whole document.
* Schematic pins go through a full 2D affine transform (rotation + horizontal
  mirror) and are matched against wires with a tolerance, including T junctions.
  Pins that cannot be resolved are reported, never dropped.
* Every document carries a ``board_identity`` so that mixing two boards in one
  round raises ``CROSS_BOARD_WARNING`` instead of silently cross-asserting.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field

EPSILON = 0.5
GROUND_NET = re.compile(r"^(?:[ADPS]?GND|VSS)[A-Za-z0-9_\-]*$|^[ADPS]?GND$", re.I)
POWER_NODES = re.compile(
    r"^(?:SW|LX|BOOT|VOUT|FB|EN|VIN|3V3|3V3_?.*|5V|5V0|5V_?.*|VDD|VCC|1V8|1V2|12V|24V|VBUS)$",
    re.I,
)
SUPPLY_RAIL_NET = re.compile(
    r"^(?:VOUT|VIN|3V3(?:_.*)?|5V0?(?:_.*)?|VDD(?:[A-Z0-9_]*)?|VCC(?:[A-Z0-9_]*)?|AVDD|VDDA|1V8|1V2|12V|24V|VBUS)$",
    re.I,
)
# Geometric hint only — never presented as a specification limit.
DECOUPLING_HINT_MIL = 400.0
DECOUPLING_HINT_MM = round(DECOUPLING_HINT_MIL * 0.0254, 2)
NARROW_POWER_MIL = 12.0
NARROW_POWER_MM = 0.30

DESIGN_SUFFIXES = {".epro", ".epro2", ".eprj3", ".esch2", ".epcb2", ".esch", ".epcb",
                   ".esym", ".efoo"}


class ParseError(ValueError):
    """The source could not be read as a design document."""


class AmbiguousDesignator(ValueError):
    """A (designator, pin) lookup matched more than one object."""

    def __init__(self, ref, pin, matches):
        self.ref, self.pin, self.matches = ref, pin, matches
        detail = "、".join(f"{m['id']}@{m['net']}" for m in matches)
        super().__init__(
            f"位号 {ref}-{pin} 在工程中命中 {len(matches)} 个对象（{detail}），"
            f"请按对象 ID 或网络二选一后再继续。")
        self.ambiguous_matches = matches


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _split_records(raw: bytes):
    """Yield ``(header, body, has_body)`` triples for one source document.

    V2 sources store the whole record in the header array and carry no body at
    all; V3/V4 sources always append ``||body|``.
    """
    for line in _decode(raw).splitlines():
        if not line.strip():
            continue
        head, sep, value = line.partition("||")
        try:
            header = json.loads(head)
        except json.JSONDecodeError as exc:
            raise ParseError(f"工程源文件记录头无法解析：{exc}") from exc
        yield header, value.removesuffix("|"), bool(sep)


def _is_v2(raw: bytes) -> bool:
    for header, _, _ in _split_records(raw):
        return isinstance(header, list)
    return False


# --------------------------------------------------------------------------- #
# IR
# --------------------------------------------------------------------------- #
@dataclass
class Component:
    id: str
    ref: str | None
    domain: str
    document_uuid: str
    x: float = 0.0
    y: float = 0.0
    rotation: float = 0.0
    mirror: bool = False
    layer: str | None = None
    value: str | None = None
    part: str | None = None
    footprint: str | None = None
    symbol: str | None = None
    attrs: dict = field(default_factory=dict)
    pins: dict = field(default_factory=dict)          # pin number -> net (schematic)
    pads: dict = field(default_factory=dict)          # pin number -> pad record (PCB)
    unresolved_pins: list = field(default_factory=list)
    pin_points: dict = field(default_factory=dict)    # pin number -> [x, y]
    pcb_inferred_pins: dict = field(default_factory=dict)  # net names taken from the PCB
    board: str | None = None

    @property
    def dnp(self) -> bool:
        return _truthy(self.attrs.get("DNP"))

    @property
    def in_bom(self) -> bool:
        value = self.attrs.get("Add into BOM")
        return value is None or str(value).strip().lower() not in ("no", "false", "0")

    def as_dict(self) -> dict:
        return {
            "id": self.id, "ref": self.ref, "value": self.value, "part": self.part,
            "footprint": self.footprint, "layer": self.layer,
            "xy": [self.x, self.y], "rotation": self.rotation, "mirror": self.mirror,
            "assembly": {k: v for k, v in self.attrs.items()
                         if k in ("DNP", "BOM", "Add into BOM")},
            "dnp": self.dnp, "in_bom": self.in_bom,
            "pins": dict(self.pins), "pads": {k: v.get("net") for k, v in self.pads.items()},
            "pcb_inferred_pins": dict(self.pcb_inferred_pins),
            "unresolved_pins": list(self.unresolved_pins),
            "document_uuid": self.document_uuid, "domain": self.domain,
            "board": self.board,
        }


@dataclass
class Trace:
    id: str
    net: str | None
    layer: str | None
    width: float | None
    start: tuple
    end: tuple
    arc_angle: float | None = None
    length: float = 0.0

    def as_dict(self, units: str) -> dict:
        out = {"id": self.id, "net": self.net, "layer": self.layer,
               f"width_{units}": self.width, f"xy_{units}": [*self.start, *self.end],
               f"length_{units}": round(self.length, 3)}
        if self.arc_angle is not None:
            out["arc_angle_deg"] = self.arc_angle
        return out


@dataclass
class Via:
    id: str
    net: str | None
    x: float
    y: float
    diameter: float | None = None

    def as_dict(self, units: str) -> dict:
        return {"id": self.id, "net": self.net, f"xy_{units}": [self.x, self.y],
                f"diameter_{units}": self.diameter}


@dataclass
class Document:
    domain: str
    uuid: str
    title: str = ""
    identity: dict = field(default_factory=dict)
    units: str = "unknown"
    format_version: str = "unknown"
    components: dict = field(default_factory=dict)     # id -> Component (ordered)
    traces: list = field(default_factory=list)
    vias: list = field(default_factory=list)
    wires: list = field(default_factory=list)           # schematic wire groups
    labels: list = field(default_factory=list)          # schematic net labels
    pours: list = field(default_factory=list)
    layers: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)
    pad_confidence: float | None = None

    def net_names(self) -> set:
        names = {t.net for t in self.traces if t.net}
        names |= {v.net for v in self.vias if v.net}
        names |= {p["net"] for c in self.components.values()
                  for p in c.pads.values() if p.get("net")}
        names |= {w["net"] for w in self.wires if w.get("net")}
        return names


class BoardIR:
    """All documents parsed in one round, plus shared symbol/footprint libraries."""

    def __init__(self):
        self.documents: list[Document] = []
        self.symbols: dict[str, list] = {}
        self.footprints: dict[str, dict] = {}
        self.warnings: list[str] = []
        self.project: dict = {}
        self.board_options: list[dict] = []
        self.target_board = ""
        self._index_dirty = True

    # -- construction ------------------------------------------------------- #
    def add(self, document: Document):
        self.documents.append(document)
        self._index_dirty = True

    # -- indexing ----------------------------------------------------------- #
    def _reindex(self):
        self._by_ref = defaultdict(list)
        self._by_id = {}
        self._by_net = defaultdict(list)
        for doc in self.documents:
            for comp in doc.components.values():
                self._by_id[comp.id] = comp
                if comp.ref:
                    self._by_ref[comp.ref].append(comp)
                for pin, net in comp.pins.items():
                    if net:
                        self._by_net[net].append((comp, pin, "sch"))
                for pin, pad in comp.pads.items():
                    if pad.get("net"):
                        self._by_net[pad["net"]].append((comp, pin, "pcb"))
        self._index_dirty = False

    def _ensure(self):
        if self._index_dirty:
            self._reindex()

    # -- queries ------------------------------------------------------------ #
    def components(self):
        self._ensure()
        return [c for d in self.documents for c in d.components.values()]

    def component(self, component_id: str):
        self._ensure()
        return self._by_id.get(component_id)

    def find(self, ref: str):
        """All components carrying ``ref``.  Never collapses duplicates."""
        self._ensure()
        return list(self._by_ref.get(ref, ()))

    def pads_for(self, ref: str, pin: str):
        """Pad records for ``(ref, pin)`` — a list, possibly longer than one."""
        matches = []
        for comp in self.find(ref):
            pad = comp.pads.get(str(pin))
            if pad:
                matches.append({"id": comp.id, "ref": comp.ref, "pin": str(pin),
                                "net": pad.get("net"), "pad_id": pad.get("pad_id"),
                                "xy": pad.get("xy"), "document_uuid": comp.document_uuid})
        return matches

    def resolve_pad(self, ref: str, pin: str) -> dict:
        """Single pad for ``(ref, pin)``; raises when the designator is ambiguous."""
        matches = self.pads_for(ref, pin)
        if not matches:
            raise ValueError(f"请核对测点映射：{ref}-{pin} 在所选 PCB 无已连接焊盘")
        if len(matches) > 1:
            raise AmbiguousDesignator(ref, str(pin), matches)
        return matches[0]

    def net_exists(self, net: str) -> bool:
        return any(net in doc.net_names() for doc in self.documents)

    def ref_exists(self, ref: str) -> bool:
        self._ensure()
        return ref in self._by_ref

    def pins_on(self, net: str):
        self._ensure()
        return list(self._by_net.get(net, ()))

    def locate_object(self, object_id: str):
        """``[(document, board)]`` for every document that owns ``object_id``."""
        return [(doc, board) for doc, board, _, _ in self.locate_object_details(object_id)]

    def locate_object_details(self, object_id: str):
        """``[(document, board, owner_ref, net)]`` for every object matching ``object_id``."""
        hits = []
        for doc in self.documents:
            board = (doc.identity or {}).get("board_name")
            comp = doc.components.get(object_id)
            if comp is not None:
                hits.append((doc, board, comp.ref, None))
            for comp in doc.components.values():
                for pad in comp.pads.values():
                    if pad.get("pad_id") == object_id:
                        hits.append((doc, board, comp.ref, pad.get("net")))
            for trace in doc.traces:
                if trace.id == object_id:
                    hits.append((doc, board, None, trace.net))
            for via in doc.vias:
                if via.id == object_id:
                    hits.append((doc, board, None, via.net))
        return hits

    @staticmethod
    def resolve_pad_in_doc(doc: Document, ref: str, pin: str) -> dict:
        """Resolve ``(ref, pin)`` strictly inside one PCB document."""
        matches = []
        for comp in doc.components.values():
            if comp.ref != ref:
                continue
            pad = comp.pads.get(str(pin))
            if pad:
                matches.append({"id": comp.id, "ref": comp.ref, "pin": str(pin),
                                "net": pad.get("net"), "pad_id": pad.get("pad_id"),
                                "xy": pad.get("xy"), "document_uuid": doc.uuid})
        if not matches:
            raise ValueError(f"请核对测点映射：{ref}-{pin} 在所选 PCB 无已连接焊盘")
        if len(matches) > 1:
            raise AmbiguousDesignator(ref, str(pin), matches)
        return matches[0]

    # -- identity ----------------------------------------------------------- #
    def identities(self):
        return [doc.identity for doc in self.documents if doc.identity]

    def groups(self):
        """Documents bucketed by board identity.

        Documents that carry no board identity at all (``None`` or empty string)
        are bucketed per source file, so two anonymous uploads are never treated
        as the same board and no schematic↔PCB assertion is made across unknown
        sources.
        """
        buckets = defaultdict(list)
        for doc in self.documents:
            identity = doc.identity or {}
            proj = (identity.get("project_uuid") or "").strip() or None
            board = (identity.get("board_name") or "").strip() or None
            key = (proj, board)
            if key == (None, None):
                key = (None, None, identity.get("source_file") or doc.uuid)
            buckets[key].append(doc)
        return dict(buckets)

    def anonymous_groups(self):
        """Groups whose identity could not be verified from the source."""
        return [key for key in self.groups() if key[0] is None and key[1] is None]

    def scoped(self, target: str = "") -> BoardIR:
        """Select an entire group before building evidence, tools and location indexes."""
        groups = self.groups()
        names = [key[1] for key in groups]
        options, selected = [], None
        for key, docs in groups.items():
            ident = docs[0].identity or {}
            name = key[1]
            project = ident.get("project_name") or ident.get("source_file") or "未命名工程"
            value = name
            label = f"{project} / {name or '未标板号'}"
            if not name or names.count(name) != 1:
                suffix = hashlib.sha256(json.dumps(key).encode()).hexdigest()[:16]
                value = f"board-{suffix}"
                label += f" · {suffix[:6]}"
            options.append({"value": value, "label": label})
            if value == target:
                selected = docs
        if not target:
            self.board_options = options
            return self
        if selected is None:
            raise ValueError("所选板号不存在或重名，请先选“全部板号”重新解析，再指定目标板。")
        scoped = BoardIR()
        scoped.board_options, scoped.target_board = options, target
        scoped.symbols, scoped.footprints, scoped.project = self.symbols, self.footprints, self.project
        scoped.warnings = [w for w in self.warnings
                           if not w.startswith(("本轮工程包含多块板", "CROSS_BOARD_WARNING"))]
        for doc in selected:
            scoped.add(doc)
        return scoped

    def board_names(self):
        return sorted({(d.identity or {}).get("board_name") for d in self.documents
                       if (d.identity or {}).get("board_name")})

    def documents_for(self, board_name):
        return [d for d in self.documents
                if (d.identity or {}).get("board_name") == board_name]

    def cross_board(self) -> bool:
        """True when one round mixes boards that came from different uploads."""
        groups = self.groups()
        if len(groups) <= 1:
            return False
        sources = {(d.identity or {}).get("source_file") for d in self.documents}
        return len(sources) > 1

    def cross_board_warnings(self) -> list[str]:
        out = []
        groups = self.groups()
        if self.cross_board():
            names = sorted({f"{(d.identity or {}).get('project_name') or '?'}"
                            f" / {(d.identity or {}).get('board_name') or '?'}"
                            for d in self.documents})
            out.append("CROSS_BOARD_WARNING：本轮文件来自多个工程或板号（" + "；".join(names)
                       + "），已禁止跨板原理图↔PCB 联合断言，请按板分别上传。")
        elif len(groups) > 1:
            names = "；".join(sorted({f"{(d.identity or {}).get('project_name') or '?'}"
                                      f" / {(d.identity or {}).get('board_name') or '?'}"
                                      for d in self.documents}))
            out.append("本轮工程包含多块板（" + names
                       + "），已按板号分别建图，跨板不建立原理图↔PCB 联合断言。")
        anonymous = self.anonymous_groups()
        if anonymous:
            out.append("以下来源没有工程/板号身份，原理图↔PCB 只在同一来源内配对，"
                       "不会跨来源联合断言：" + "、".join(
                           str((self.groups()[key][0].identity or {}).get("source_file")
                               or key[2]) for key in anonymous))
        return out

    def overview(self) -> dict:
        comps = self.components()
        return {
            "documents": [{"domain": d.domain, "uuid": d.uuid, "title": d.title,
                           "units": d.units, "format_version": d.format_version,
                           "components": len(d.components), "traces": len(d.traces),
                           "vias": len(d.vias), "nets": len(d.net_names())}
                          for d in self.documents],
            "components_total": len(comps),
            "nets_total": len({n for d in self.documents for n in d.net_names()}),
            "symbols": len(self.symbols),
            "footprints": len(self.footprints),
            "cross_board": self.cross_board(),
        }


def _truthy(value) -> bool:
    if value is None:
        return False
    return str(value).strip().lower() in ("yes", "true", "1", "dnp", "y")


# --------------------------------------------------------------------------- #
# V3/V4 record stream (DOCHEAD / ticket / DELETE_DOC)
# --------------------------------------------------------------------------- #
def _ticket_of(header):
    """Revision ticket of a record; ``null`` and missing both mean "no ticket"."""
    value = header.get("ticket")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _read_v3(raw: bytes):
    """Return ``[(domain, uuid, meta, records)]`` with revisions and deletions applied.

    A stream may carry several ``DOCHEAD`` blocks for the same document UUID —
    an incremental save appends a new block instead of rewriting the file.  All
    blocks of one UUID are therefore merged into a single entry list and replayed
    together in ``(ticket, file order)`` order, so a deletion in a later block
    really removes the record created in an earlier one.
    """
    blocks = {}
    order_of = {}
    current = None
    for order, (header, body, has_body) in enumerate(_split_records(raw)):
        typ = header.get("type") if isinstance(header, dict) else None
        if typ is None:
            raise ParseError("V3/V4 源文件的记录头必须是对象")
        if not has_body:
            raise ParseError("工程源文件记录不完整")
        if typ == "DOCHEAD":
            meta = json.loads(body) if body else {}
            if not isinstance(meta, dict):
                raise ParseError("DOCHEAD 内容无效")
            uuid = meta.get("uuid", "")
            current = blocks.setdefault(uuid, {"meta": meta, "entries": [],
                                              "deleted": False})
            current["meta"] = {**current["meta"], **meta}
            order_of.setdefault(uuid, order)
            if meta.get("isDelete") is True:
                current["deleted"] = True
            continue
        if current is None:
            continue
        current["entries"].append((_ticket_of(header), order, typ, header, body))

    out = []
    deleted = set()
    for uuid, block in blocks.items():
        if block["deleted"]:
            deleted.add(uuid)
            continue
        meta = block["meta"]
        domain = meta.get("docType")
        records = {}
        def _entry_sort_key(entry):
            ticket, order, _typ, hdr, _body = entry
            client = hdr.get("client")
            has_client = 1 if client is not None else 0
            # Same ticket tie-breaker: smaller client wins (so apply larger client first).
            if isinstance(client, (int, float)) and not isinstance(client, bool):
                return (ticket, has_client, 0, -client, order)
            if isinstance(client, str):
                # Lexicographically smaller client wins -> sort descending by string codepoints.
                return (ticket, has_client, 1, tuple(-ord(ch) for ch in client), order)
            return (ticket, 0, 2, 0, order)

        for ticket, order, typ, header, body in sorted(block["entries"],
                                                       key=_entry_sort_key):
            if typ == "DELETE_DOC":
                payload = {}
                if body:
                    try:
                        payload = json.loads(body)
                    except json.JSONDecodeError:
                        payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                flag = payload.get("isDelete", header.get("isDelete"))
                if flag is True:
                    deleted.add(payload.get("uuid") or payload.get("docUuid")
                                or payload.get("documentUuid") or uuid)
                continue
            raw_id = header.get("id", "")
            if not body:
                records.pop((typ, raw_id), None)
                continue
            try:
                item = json.loads(body)
            except json.JSONDecodeError as exc:
                raise ParseError(f"记录 {typ} 内容无法解析：{exc}") from exc
            # An explicit null or empty string is a deletion marker, not a value.
            if item is None or item == "":
                records.pop((typ, raw_id), None)
                continue
            if isinstance(item, dict):
                key_id = raw_id
                # V3 PAD_NET records may share component id as header.id while
                # differentiating pads via padNum / padNumber / pin in the body.
                if typ == "PAD_NET" and not (isinstance(raw_id, str) and raw_id.startswith("[")):
                    pad_num = item.get("padNum") or item.get("padNumber") or item.get("pin")
                    if pad_num not in (None, ""):
                        key_id = f"{raw_id}::{pad_num}"
                records[(typ, key_id)] = item
            else:
                records.pop((typ, raw_id), None)
        out.append((domain, uuid, meta, records))
    return [d for d in out if d[1] not in deleted]


# --------------------------------------------------------------------------- #
# V2 record stream (arrays)
# --------------------------------------------------------------------------- #
def _read_v2_sections(raw: bytes):
    """Split a V2 record stream into ``[(domain, version, rows), ...]`` by ``DOCTYPE``.

    Some exported ``.epcb`` files embed one or more ``FOOTPRINT`` sections before
    the actual ``PCB`` section; splitting by ``DOCTYPE`` ensures embedded
    footprints never mask the PCB that follows them.
    """
    rows = [header for header, _, _ in _split_records(raw)]
    sections = []
    current_domain, current_version, current_rows = None, "unknown", []
    for row in rows:
        if isinstance(row, list) and row and row[0] == "DOCTYPE":
            if current_domain is not None and current_rows:
                sections.append((current_domain, current_version, current_rows))
            current_domain = row[1] if len(row) > 1 else "UNKNOWN"
            current_version = str(row[2]) if len(row) > 2 else "unknown"
            current_rows = [row]
        else:
            current_rows.append(row)
    if current_domain is not None and current_rows:
        sections.append((current_domain, current_version, current_rows))
    elif current_rows:
        sections.append(("UNKNOWN", "unknown", current_rows))
    return sections


def _read_v2(raw: bytes):
    sections = _read_v2_sections(raw)
    if not sections:
        return "UNKNOWN", "unknown", []
    for section in sections:
        if section[0] in ("PCB", "SCH"):
            return section
    return sections[0]


def _parse_v2_footprint_rows(rows):
    pads, uuid = {}, ""
    for row in rows:
        if not isinstance(row, list) or not row:
            continue
        if row[0] == "HEAD" and len(row) > 1 and isinstance(row[1], dict):
            uuid = row[1].get("uuid", "")
        elif row[0] == "PAD" and len(row) > 7:
            pads[row[1]] = {"number": str(row[5]), "x": row[6], "y": row[7],
                            "rotation": row[8] if len(row) > 8 else 0}
    return uuid, pads


# --------------------------------------------------------------------------- #
# Geometry helpers
# --------------------------------------------------------------------------- #
def transform(px: float, py: float, cx: float, cy: float, rotation: float, mirror: bool):
    """Component-local → sheet coordinates.

    The 嘉立创 schematic component format applies the rotation **first** and the
    horizontal mirror **afterwards** (mirror flips the already-rotated ``x``).
    Rotation is clockwise in screen space, where ``y`` grows downwards.
    """
    angle = math.radians(rotation or 0)
    cos, sin = math.cos(angle), math.sin(angle)
    x = px * cos - py * sin
    y = px * sin + py * cos
    if mirror:
        x = -x
    return (cx + x, cy + y)


def _position(item):
    """Component origin, tolerating both ``x``/``y`` and ``positionX``/``positionY``."""
    x = item.get("x")
    y = item.get("y")
    if x is None:
        x = item.get("positionX", 0)
    if y is None:
        y = item.get("positionY", 0)
    return x or 0, y or 0


def arc_length(start, end, angle_deg: float) -> float:
    chord = math.dist(start, end)
    theta = math.radians(abs(angle_deg))
    if theta < 1e-9 or abs(theta - 2 * math.pi) < 1e-9:
        return chord
    radius = chord / (2 * math.sin(theta / 2))
    return radius * theta


def _point_on_segment(point, a, b, eps=EPSILON) -> bool:
    if math.dist(a, b) < 1e-9:
        return False
    px, py = point
    ax, ay = a
    bx, by = b
    cross = (px - ax) * (by - ay) - (py - ay) * (bx - ax)
    if abs(cross) > eps * max(1.0, math.dist(a, b)):
        return False
    dot = (px - ax) * (bx - ax) + (py - ay) * (by - ay)
    if dot < -eps:
        return False
    length_sq = (bx - ax) ** 2 + (by - ay) ** 2
    return dot <= length_sq + eps


class _Union:
    def __init__(self):
        self.parent = {}

    def find(self, item):
        self.parent.setdefault(item, item)
        while self.parent[item] != item:
            self.parent[item] = self.parent[self.parent[item]]
            item = self.parent[item]
        return item

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


# --------------------------------------------------------------------------- #
# Symbol / footprint libraries
# --------------------------------------------------------------------------- #
def parse_symbols(raw: bytes) -> dict:
    """Return ``{symbol_uuid: [pin, ...]}`` for every symbol document in ``raw``.

    A stream may carry several symbol documents; each keeps its own UUID so a
    component referencing ``Symbol`` always resolves to the right pin list.
    """
    result = {}
    if _is_v2(raw):
        rows = [h for h, _, _ in _split_records(raw)]
        numbers, names = {}, {}
        for row in rows:
            if row and row[0] == "ATTR" and len(row) > 4:
                if row[3] == "NUMBER":
                    numbers[row[2]] = row[4]
                elif row[3] == "NAME":
                    names[row[2]] = row[4]
        pins = []
        for row in rows:
            if row and row[0] == "PIN" and len(row) > 7:
                pins.append({"id": row[1], "part": row[2], "x": row[4], "y": row[5],
                             "length": row[6], "rotation": row[7],
                             "number": numbers.get(row[1]), "name": names.get(row[1])})
        uuid = ""
        for row in rows:
            if row and row[0] == "HEAD" and len(row) > 1 and isinstance(row[1], dict):
                uuid = row[1].get("uuid", "")
        result[uuid] = pins
        return result

    for domain, doc_uuid, meta, records in _read_v3(raw):
        if domain != "SYMBOL":
            continue
        numbers = {v.get("parentId"): v.get("value") for (typ, _), v in records.items()
                   if typ == "ATTR" and v.get("key") in ("Pin Number", "NUMBER")}
        names = {v.get("parentId"): v.get("value") for (typ, _), v in records.items()
                 if typ == "ATTR" and v.get("key") in ("Pin Name", "NAME")}
        pins = []
        for (typ, oid), item in records.items():
            if typ != "PIN":
                continue
            pins.append({"id": oid, "part": item.get("partId"),
                         "x": item.get("x", item.get("positionX", 0)),
                         "y": item.get("y", item.get("positionY", 0)),
                         "length": item.get("length", 0),
                         "rotation": item.get("rotation", 0),
                         "number": numbers.get(oid), "name": names.get(oid)})
        result[doc_uuid] = pins
    return result


def parse_symbol(raw: bytes) -> tuple[str, list]:
    """Backwards compatible view returning the first symbol of a stream."""
    result = parse_symbols(raw)
    if not result:
        return "", []
    uuid = next(iter(result))
    return uuid, result[uuid]


def parse_footprints(raw: bytes) -> dict[str, dict]:
    """Return ``{footprint_uuid: {pad_id: {...}}}`` for all footprints in ``raw``."""
    out: dict[str, dict] = {}
    if _is_v2(raw):
        pads = {}
        uuid = ""
        for row, _, _ in _split_records(raw):
            if not isinstance(row, list) or not row:
                continue
            if row[0] == "HEAD" and len(row) > 1 and isinstance(row[1], dict):
                uuid = row[1].get("uuid", "")
            elif row[0] == "PAD" and len(row) > 7:
                pads[row[1]] = {"number": str(row[5]), "x": row[6], "y": row[7],
                                "rotation": row[8] if len(row) > 8 else 0}
        if uuid or pads:
            out[uuid] = pads
        return out
    for domain, doc_uuid, meta, records in _read_v3(raw):
        if domain != "FOOTPRINT":
            continue
        pads = {}
        for (typ, oid), item in records.items():
            if typ != "PAD":
                continue
            num = item.get("number")
            if num in (None, ""):
                num = item.get("padNumber")
            if num in (None, ""):
                num = item.get("num")
            px = item.get("x") if item.get("x") is not None else item.get("centerX", 0)
            py = item.get("y") if item.get("y") is not None else item.get("centerY", 0)
            rot = item.get("rotation") if item.get("rotation") is not None else (item.get("angle") or 0)
            pads[oid] = {"number": str(num if num is not None else ""),
                         "x": px, "y": py, "rotation": rot}
        out[doc_uuid or ""] = pads
    return out


def parse_footprint(raw: bytes) -> tuple[str, dict]:
    """Return ``(uuid, {pad_id: {...}})`` for one ``.efoo`` / footprint document."""
    all_fps = parse_footprints(raw)
    if not all_fps:
        return "", {}
    uuid, pads = next(iter(all_fps.items()))
    return uuid, pads


# --------------------------------------------------------------------------- #
# Document builders
# --------------------------------------------------------------------------- #
def _v2_attrs(rows, parent_index, key_index, value_index):
    attrs = defaultdict(dict)
    for row in rows:
        if row and row[0] == "ATTR" and len(row) > value_index:
            attrs[row[parent_index]][row[key_index]] = row[value_index]
    return attrs


def _v3_attrs(records):
    attrs = defaultdict(dict)
    for (typ, _), item in records.items():
        if typ == "ATTR":
            attrs[item.get("parentId")][item.get("key")] = item.get("value")
    return attrs


def build_pcb_document(domain, uuid, records_or_rows, *, identity, title="",
                       units_hint=None, version="unknown", footprints=None,
                       is_v2=False, sha256=""):
    doc = Document(domain=domain, uuid=uuid, title=title, identity=identity,
                   format_version=version)
    footprints = footprints or {}
    if is_v2:
        rows = records_or_rows
        attrs = _v2_attrs(rows, 3, 7, 8)
        for row in rows:
            if not isinstance(row, list) or not row:
                continue
            if row[0] == "LAYER" and len(row) > 2:
                doc.layers[str(row[1])] = row[2]
            elif row[0] == "CANVAS" and len(row) > 3:
                doc.units = str(row[3])
        components = {}
        for row in rows:
            if row and row[0] == "COMPONENT" and len(row) > 7:
                cid = row[1]
                a = {**(row[7] or {}), **attrs.get(cid, {})}
                components[cid] = Component(
                    id=cid, ref=a.get("Designator"), domain=domain, document_uuid=uuid,
                    x=row[4], y=row[5], rotation=row[6] or 0,
                    layer=doc.layers.get(str(row[3])),
                    value=a.get("Value"), part=a.get("Manufacturer Part"),
                    footprint=a.get("Footprint"), symbol=a.get("Symbol"), attrs=a)
        pad_rows = [r for r in rows if r and r[0] == "PAD_NET" and len(r) > 4]
        for row in pad_rows:
            comp = components.get(row[1])
            if comp is None:
                continue
            comp.pads[str(row[2])] = {"pad_id": row[4], "net": row[3], "xy": None}
        for row in rows:
            if not row:
                continue
            if row[0] == "LINE" and len(row) > 9:
                start, end = (row[5], row[6]), (row[7], row[8])
                doc.traces.append(Trace(row[1], row[3], doc.layers.get(str(row[4])),
                                        row[9], start, end, None,
                                        math.dist(start, end)))
            elif row[0] == "ARC" and len(row) > 10:
                start, end = (row[5], row[6]), (row[7], row[8])
                angle = row[9]
                doc.traces.append(Trace(row[1], row[3], doc.layers.get(str(row[4])),
                                        row[10], start, end, angle,
                                        arc_length(start, end, angle)))
            elif row[0] == "VIA" and len(row) > 7:
                doc.vias.append(Via(row[1], row[3], row[5], row[6],
                                    row[7] if len(row) > 7 else None))
            elif row[0] == "POUR" and len(row) > 4:
                doc.pours.append({"id": row[1], "net": row[3],
                                  "layer": doc.layers.get(str(row[4]))})
        doc.components = components
    else:
        records = records_or_rows
        attrs = _v3_attrs(records)
        doc.units = units_hint or "unknown"
        for (typ, oid), item in records.items():
            if typ == "LAYER":
                doc.layers[str(item.get("id", oid))] = item.get("name")
        # Pass 1: components, so PAD_NET records that appear before their
        # COMPONENT record in the stream still find their owner.
        for (typ, oid), item in records.items():
            if typ != "COMPONENT":
                continue
            a = {**(item.get("attrs") or {}), **attrs.get(oid, {})}
            x, y = _position(item)
            rot = item.get("rotation")
            if rot is None:
                rot = item.get("angle", 0)
            doc.components[oid] = Component(
                id=oid, ref=a.get("Designator"), domain=domain, document_uuid=uuid,
                x=x, y=y, rotation=rot or 0,
                mirror=bool(item.get("isMirror")),
                layer=doc.layers.get(str(item.get("layerId"))),
                value=a.get("Value"), part=a.get("Manufacturer Part"),
                footprint=a.get("Footprint"), symbol=a.get("Symbol"), attrs=a)
        # Pass 2: everything that references a component.
        for (typ, oid), item in records.items():
            if typ == "PAD_NET":
                comp_id, pin_num = None, ""
                if isinstance(oid, str) and "::" in oid and not oid.startswith("["):
                    comp_id, pin_num = oid.split("::", 1)
                else:
                    try:
                        key = json.loads(oid) if isinstance(oid, str) else oid
                    except json.JSONDecodeError:
                        key = [None, oid, ""]
                    if isinstance(key, list) and len(key) > 1:
                        comp_id = key[1]
                        pin_num = str(key[2]) if len(key) > 2 else ""
                    else:
                        comp_id = oid
                comp_id = item.get("compId") or item.get("componentId") or item.get("parentId") or comp_id
                if not pin_num:
                    raw_pin = item.get("padNum")
                    if raw_pin in (None, ""):
                        raw_pin = item.get("padNumber")
                    if raw_pin in (None, ""):
                        raw_pin = item.get("pin")
                    pin_num = str(raw_pin if raw_pin is not None else "")
                comp = doc.components.get(comp_id)
                if comp is not None and pin_num != "":
                    net_val = item.get("padNet") or item.get("netName") or item.get("net")
                    comp.pads[pin_num] = {"pad_id": item.get("padId") or item.get("id"),
                                          "net": net_val, "xy": None}
            elif typ in ("LINE", "ARC") and item.get("netName"):
                start = (item.get("startX", 0), item.get("startY", 0))
                end = (item.get("endX", 0), item.get("endY", 0))
                angle = item.get("angle") if typ == "ARC" else item.get("arcAngle")
                length = arc_length(start, end, angle) if angle else math.dist(start, end)
                doc.traces.append(Trace(oid, item.get("netName"),
                                        doc.layers.get(str(item.get("layerId"))),
                                        item.get("width"), start, end, angle, length))
            elif typ == "VIA" and item.get("netName"):
                diam = item.get("diameter")
                if diam is None:
                    diam = item.get("viaDiameter")
                doc.vias.append(Via(oid, item.get("netName"), item.get("centerX", 0),
                                    item.get("centerY", 0), diam))
            elif typ == "POUR":
                doc.pours.append({"id": oid, "net": item.get("netName"),
                                  "layer": doc.layers.get(str(item.get("layerId")))})
    if doc.units == "unknown":
        doc.warnings.append(
            "未能从文档记录探测到长度单位，长度数值按原始记录保留，请以 EDA 导出单位为准。")
    for comp in doc.components.values():
        comp.board = (identity or {}).get("board_name")
    _attach_pad_positions(doc, footprints)
    return doc


def _attach_pad_positions(doc: Document, footprints: dict):
    """Resolve absolute pad coordinates from the footprint library."""
    if not footprints:
        return
    total = matched = 0
    anchors = defaultdict(list)
    for trace in doc.traces:
        if trace.net:
            anchors[trace.net].append(trace.start)
            anchors[trace.net].append(trace.end)
    for via in doc.vias:
        if via.net:
            anchors[via.net].append((via.x, via.y))
    for comp in doc.components.values():
        library = footprints.get(comp.footprint or "")
        if not library:
            continue
        for pin, pad in comp.pads.items():
            entry = library.get(pad.get("pad_id"))
            if not entry:
                continue
            point = transform(entry["x"], entry["y"], comp.x, comp.y,
                              comp.rotation, comp.mirror)
            pad["xy"] = [round(point[0], 3), round(point[1], 3)]
            pad["footprint_pad"] = entry["number"]
            total += 1
            if pad.get("net") and any(
                    math.dist(point, anchor) < 1.0 for anchor in anchors.get(pad["net"], ())):
                matched += 1
    if total:
        doc.pad_confidence = round(matched / total, 3)
        if doc.pad_confidence < 0.2:
            doc.warnings.append(
                f"焊盘绝对坐标由封装库推算，仅 {doc.pad_confidence:.0%} 与同网络走线端点重合，"
                "去耦距离等几何线索仅供参考。")


def build_sch_document(domain, uuid, records_or_rows, *, identity, title="",
                       version="unknown", symbols=None, is_v2=False):
    doc = Document(domain=domain, uuid=uuid, title=title, identity=identity,
                   format_version=version)
    symbols = symbols or {}
    wire_groups = []
    labels = []
    if is_v2:
        rows = records_or_rows
        attrs = _v2_attrs(rows, 2, 3, 4)
        for row in rows:
            if not isinstance(row, list) or not row:
                continue
            if row[0] == "COMPONENT" and len(row) > 6:
                a = {**(row[7] if len(row) > 7 and row[7] else {}), **attrs.get(row[1], {})}
                doc.components[row[1]] = Component(
                    id=row[1], ref=a.get("Designator"), domain=domain, document_uuid=uuid,
                    x=row[3], y=row[4], rotation=row[5] or 0, mirror=bool(row[6]),
                    value=a.get("Value"), part=a.get("Manufacturer Part"),
                    symbol=a.get("Symbol"), attrs=a)
            elif row[0] == "WIRE" and len(row) > 2:
                segments, points = [], []
                for poly in row[2]:
                    pts = [(poly[i], poly[i + 1]) for i in range(0, len(poly) - 1, 2)]
                    points.extend(pts)
                    segments.extend((a, b) for a, b in zip(pts, pts[1:]) if a != b)
                wire_groups.append({"id": row[1], "net": attrs.get(row[1], {}).get("NET"),
                                    "segments": segments, "points": points})
            elif row[0] in ("NETLABEL", "NETPORT") and len(row) > 2:
                labels.append({"id": row[1], "net": row[2] if isinstance(row[2], str) else None,
                               "xy": [row[3], row[4]] if len(row) > 4 else None})
    else:
        records = records_or_rows
        attrs = _v3_attrs(records)
        segments_by_group = defaultdict(list)
        points_by_group = defaultdict(list)
        for (typ, oid), item in records.items():
            if typ == "COMPONENT":
                a = {**(item.get("attrs") or {}), **attrs.get(oid, {})}
                x, y = _position(item)
                doc.components[oid] = Component(
                    id=oid, ref=a.get("Designator"), domain=domain, document_uuid=uuid,
                    x=x, y=y, rotation=item.get("rotation", 0) or 0,
                    mirror=bool(item.get("isMirror")),
                    value=a.get("Value"), part=a.get("Manufacturer Part"),
                    symbol=a.get("Symbol"), attrs=a)
            elif typ == "LINE" and item.get("lineGroup"):
                a = (item.get("startX", 0), item.get("startY", 0))
                b = (item.get("endX", 0), item.get("endY", 0))
                points_by_group[item["lineGroup"]].extend([a, b])
                if a != b:
                    segments_by_group[item["lineGroup"]].append((a, b))
            elif typ == "WIRE":
                dots = item.get("dots") or item.get("points") or []
                polys = []
                if isinstance(dots, list) and dots:
                    if isinstance(dots[0], list):
                        polys = dots
                    elif len(dots) >= 4:
                        polys = [dots]
                w_segs, w_pts = [], []
                for poly in polys:
                    if isinstance(poly, list) and len(poly) >= 2:
                        if isinstance(poly[0], dict):
                            pts = [(p.get("x", 0), p.get("y", 0)) for p in poly]
                        else:
                            pts = [(poly[i], poly[i + 1]) for i in range(0, len(poly) - 1, 2)]
                        w_pts.extend(pts)
                        w_segs.extend((a, b) for a, b in zip(pts, pts[1:]) if a != b)
                w_net = item.get("net") or item.get("netName") or attrs.get(oid, {}).get("NET")
                if w_segs or w_pts:
                    wire_groups.append({"id": oid, "net": w_net,
                                        "segments": w_segs, "points": w_pts})
            elif typ in ("NETLABEL", "NETPORT", "POWER"):
                x, y = _position(item)
                labels.append({"id": oid, "net": item.get("net") or item.get("netName")
                               or item.get("value"), "xy": [x, y]})
        for group in set(segments_by_group) | set(points_by_group):
            wire_groups.append({"id": group, "net": attrs.get(group, {}).get("NET"),
                                "segments": segments_by_group.get(group, []),
                                "points": points_by_group.get(group, [])})
    doc.wires = wire_groups
    doc.labels = [label for label in labels if label.get("net")]
    for comp in doc.components.values():
        comp.board = (identity or {}).get("board_name")
    _resolve_schematic_pins(doc, symbols)
    return doc


def _resolve_schematic_pins(doc: Document, symbols: dict):
    """Map every component pin onto a net using tolerance + T-junction matching."""
    for comp in doc.components.values():
        comp.unresolved_pins = []
        comp.pins = {}
        comp.pin_points = {}
        comp.pcb_inferred_pins = {}
    union = _Union()
    segments = []
    vertices = []
    for group in doc.wires:
        for a, b in group["segments"]:
            segments.append((a, b, group))
            vertices.extend([a, b])
            # Every segment connects both of its own ends, so a multi-segment
            # polyline propagates its net all the way to the far pin.
            union.union(a, b)
        vertices.extend(group.get("points", ()))
    # Vertices that coincide within tolerance belong to the same electrical node.
    # Inspect the 3x3 neighborhood of grid buckets so points straddling a
    # cell boundary (e.g., 0.24 vs 0.26 at EPSILON=0.5) are still merged.
    buckets = defaultdict(list)
    for point in vertices:
        buckets[(int(math.floor(point[0] / EPSILON)), int(math.floor(point[1] / EPSILON)))].append(point)
    for (bx, by), points in list(buckets.items()):
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                if (dx, dy) < (0, 0):
                    continue
                neighbors = buckets.get((bx + dx, by + dy))
                if not neighbors:
                    continue
                for a in points:
                    for b in neighbors:
                        if a != b and math.dist(a, b) <= EPSILON:
                            union.union(a, b)
    # T junctions: a vertex sitting in the interior of a segment joins both ends.
    for a, b, _ in segments:
        for point in vertices:
            if point in (a, b):
                continue
            if _point_on_segment(point, a, b):
                union.union(a, point)

    pin_points = []
    for comp in doc.components.values():
        library = symbols.get(comp.symbol or "")
        if library is None:
            comp.unresolved_pins.append({"pin": "*", "reason": "符号库缺失"})
            continue
        if not library:
            comp.unresolved_pins.append({"pin": "*", "reason": "符号没有引脚（标题栏或纯图形）"})
            continue
        for pin in library:
            number = pin.get("number")
            if number is None:
                continue
            point = transform(pin["x"], pin["y"], comp.x, comp.y, comp.rotation, comp.mirror)
            comp.pin_points[str(number)] = [round(point[0], 3), round(point[1], 3)]
            pin_points.append((comp, str(number), point))

    for comp, number, point in pin_points:
        node = None
        for vertex in vertices:
            if math.dist(vertex, point) <= EPSILON:
                node = vertex
                break
        if node is None:
            for a, b, _ in segments:
                if _point_on_segment(point, a, b):
                    node = a
                    break
        if node is None:
            comp.unresolved_pins.append({"pin": number, "reason": "引脚未落在任何导线上",
                                         "xy": [round(point[0], 3), round(point[1], 3)]})
            continue
        union.union(node, point)

    names = defaultdict(set)
    for group in doc.wires:
        if group.get("net") and group["segments"]:
            for seg_a, seg_b in group["segments"]:
                names[union.find(seg_a)].add(group["net"])
                names[union.find(seg_b)].add(group["net"])
    for label in doc.labels:
        if not label.get("xy") or label["xy"][0] is None:
            continue
        point = (label["xy"][0], label["xy"][1])
        for a, b, _ in segments:
            if math.dist(a, point) <= EPSILON or math.dist(b, point) <= EPSILON \
                    or _point_on_segment(point, a, b):
                names[union.find(a)].add(label["net"])
                break

    doc._union = union
    doc._names = names
    doc._pin_nodes = {(comp.id, number): point for comp, number, point in pin_points}
    for comp, number, point in pin_points:
        root = union.find(point)
        found = names.get(root)
        if not found:
            comp.unresolved_pins.append({"pin": number, "reason": "所连导线没有网络名",
                                         "xy": [round(point[0], 3), round(point[1], 3)]})
            continue
        if len(found) > 1:
            doc.warnings.append(
                f"{comp.ref or comp.id}-{number} 所连导线存在多个网络名 {sorted(found)}，"
                "已保留全部候选，未静默选择。")
        comp.pins[number] = sorted(found)[0]


def name_schematic_nets_from_pcb(ir: BoardIR):
    """Fill unnamed schematic nets using PCB pad nets of the *same board*.

    A schematic page is only paired with PCB documents that share its
    ``(project_uuid, board_name)`` identity, so 甲板's schematic can never be
    named from 乙板's PCB.
    """
    groups = ir.groups()
    for key, docs in groups.items():
        pcb_comps = [c for d in docs if d.domain == "PCB" for c in d.components.values()]
        if not pcb_comps:
            continue
        by_ref = defaultdict(list)
        for comp in pcb_comps:
            if comp.ref:
                by_ref[comp.ref].append(comp)
        for doc in docs:
            if doc.domain not in ("SCH", "SCH_PAGE"):
                continue
            union = getattr(doc, "_union", None)
            names = getattr(doc, "_names", None)
            if union is None:
                continue
            for comp in doc.components.values():
                candidates = by_ref.get(comp.ref or "", [])
                if len(candidates) != 1:
                    continue
                pcb_comp = candidates[0]
                pin_nodes = getattr(doc, "_pin_nodes", {})
                for number, point in comp.pin_points.items():
                    pad = pcb_comp.pads.get(number)
                    if not pad or not pad.get("net"):
                        continue
                    node = pin_nodes.get((comp.id, number), tuple(point))
                    root = union.find(node)
                    # Only fill nets the sheet itself never named; never override a
                    # schematic net label with a PCB net that merely happens to match.
                    if root not in names:
                        names[root] = {pad["net"]}
            pin_nodes = getattr(doc, "_pin_nodes", {})
            for comp in doc.components.values():
                for number, point in comp.pin_points.items():
                    if comp.pins.get(number):
                        continue
                    node = pin_nodes.get((comp.id, number), tuple(point))
                    found = names.get(union.find(node))
                    if not found:
                        continue
                    if len(found) > 1:
                        doc.warnings.append(
                            f"{comp.ref or comp.id}-{number} 同时连到 {sorted(found)}，"
                            "已保留全部候选，未静默选择。")
                    net = sorted(found)[0]
                    # The sheet itself never named this net.  Record the PCB
                    # inference separately without writing it back into
                    # ``comp.pins``, so two-domain consistency checks only
                    # compare independent schematic evidence against PCB pads.
                    comp.pcb_inferred_pins[str(number)] = net


# --------------------------------------------------------------------------- #
# Top level entry points
# --------------------------------------------------------------------------- #
def _clean_id(value):
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _identity(project_name, project_uuid, board_name, document_uuid, domain, sha256,
              source_file=None, archive_member=None):
    out = {"project_name": _clean_id(project_name),
           "project_uuid": _clean_id(project_uuid),
           "board_name": _clean_id(board_name),
           "document_uuid": _clean_id(document_uuid),
           "domain": domain, "sha256": sha256, "source_file": source_file}
    if archive_member:
        out["archive_member"] = archive_member
    return out


def parse_epro(name: str, raw: bytes) -> BoardIR:
    """Parse a V2 ``.epro`` / ``.epro2`` archive."""
    ir = BoardIR()
    try:
        archive = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise ParseError(f"{name} 不是可读取的工程压缩包") from exc
    with archive:
        names = archive.namelist()
        if "project.json" not in names:
            raise ParseError(f"{name} 缺少 project.json")
        project_raw = archive.read("project.json")
        project = json.loads(_decode(project_raw))
        ir.project = project
        project_name = (project.get("config") or {}).get("title") or name
        project_uuid = "epro-" + _sha256(project_raw)[:32]
        for member in names:
            if member.endswith(".esym"):
                for uuid, pins in parse_symbols(archive.read(member)).items():
                    ir.symbols[uuid or member.split("/")[-1][:-5]] = pins
            elif member.endswith(".efoo"):
                uuid, pads = parse_footprint(archive.read(member))
                ir.footprints[uuid or member.split("/")[-1][:-5]] = pads
        boards = project.get("boards") or {}
        schematics = project.get("schematics") or {}
        pcb_titles = project.get("pcbs") or {}

        def board_of(kind, doc_uuid):
            for board_name, mapping in boards.items():
                if kind == "pcb" and mapping.get("pcb") == doc_uuid:
                    return board_name
                if kind == "sch" and mapping.get("schematic") == doc_uuid:
                    return board_name
            return None

        def sheet_uuid(sch_uuid, stem):
            sch = schematics.get(sch_uuid, {})
            for sheet in sch.get("sheets", []):
                if str(sheet.get("id")) == stem:
                    return sheet.get("uuid") or sch_uuid
            return sch_uuid

        def sheet_title(sch_uuid, stem):
            sch = schematics.get(sch_uuid, {})
            for sheet in sch.get("sheets", []):
                if str(sheet.get("id")) == stem:
                    return sheet.get("name") or sheet.get("display_title") or ""
            return sch.get("name", "")

        for member in sorted(names):
            if member.startswith("PCB/") and member.endswith(".epcb"):
                doc_raw = archive.read(member)
                doc_uuid = member.split("/")[-1][:-5]
                sections = _read_v2_sections(doc_raw)
                pcb_found = False
                for domain, version, rows in sections:
                    if domain == "FOOTPRINT":
                        fp_uuid, pads = _parse_v2_footprint_rows(rows)
                        ir.footprints[fp_uuid or doc_uuid] = pads
                        continue
                    if domain != "PCB":
                        ir.warnings.append(f"{member} 中的 {domain} 分段未纳入诊断。")
                        continue
                    pcb_found = True
                    ir.add(build_pcb_document(
                        "PCB", doc_uuid, rows, is_v2=True, version=version,
                        title=pcb_titles.get(doc_uuid, ""), footprints=ir.footprints,
                        identity=_identity(project_name, project_uuid,
                                           board_of("pcb", doc_uuid), doc_uuid, "PCB",
                                           _sha256(doc_raw), name, archive_member=member)))
                if not pcb_found:
                    ir.warnings.append(
                        f"{member} 仅含封装分段而无 PCB 分段，已按封装库读取。")
            elif member.startswith("SHEET/") and member.endswith(".esch"):
                doc_raw = archive.read(member)
                sch_uuid = member.split("/")[1]
                stem = member.split("/")[-1][:-5]
                domain, version, rows = _read_v2(doc_raw)
                if domain != "SCH":
                    ir.warnings.append(f"{member} 的文档类型 {domain} 未纳入诊断。")
                    continue
                ir.add(build_sch_document(
                    "SCH_PAGE", sheet_uuid(sch_uuid, stem), rows, is_v2=True,
                    version=version, title=sheet_title(sch_uuid, stem),
                    symbols=ir.symbols,
                    identity=_identity(project_name, project_uuid,
                                       board_of("sch", sch_uuid),
                                       sheet_uuid(sch_uuid, stem), "SCH_PAGE",
                                       _sha256(doc_raw), name, archive_member=member)))
    name_schematic_nets_from_pcb(ir)
    ir.warnings.extend(ir.cross_board_warnings())
    return ir


def parse_document(name: str, raw: bytes, meta: dict | None = None) -> BoardIR:
    """Parse a single ``.esch2`` / ``.epcb2`` / editor-plugin source document."""
    meta = meta or {}
    ir = BoardIR()
    suffix = name.rsplit(".", 1)[-1].lower()
    if _is_v2(raw):
        domain, version, rows = _read_v2(raw)
        if domain == "PCB":
            ir.add(build_pcb_document("PCB", meta.get("documentUuid", ""), rows, is_v2=True,
                                      version=version, title=meta.get("title", ""),
                                      identity=_identity(meta.get("projectName"),
                                                         meta.get("projectUuid"),
                                                         meta.get("boardName"),
                                                         meta.get("documentUuid"), "PCB",
                                                         _sha256(raw), name)))
        elif domain == "SYMBOL":
            for uuid, pins in parse_symbols(raw).items():
                ir.symbols[uuid or meta.get("documentUuid", "")] = pins
        elif domain == "FOOTPRINT":
            uuid, pads = parse_footprint(raw)
            ir.footprints[uuid or meta.get("documentUuid", "")] = pads
        else:
            ir.add(build_sch_document("SCH_PAGE", meta.get("documentUuid", ""), rows,
                                      is_v2=True, version=version,
                                      title=meta.get("title", ""), symbols=ir.symbols,
                                      identity=_identity(meta.get("projectName"),
                                                         meta.get("projectUuid"),
                                                         meta.get("boardName"),
                                                         meta.get("documentUuid"),
                                                         "SCH_PAGE", _sha256(raw), name)))
    else:
        for domain, uuid, doc_meta, records in _read_v3(raw):
            if domain in ("SCH", "SCH_PAGE", "PCB"):
                uuid = uuid or meta.get("documentUuid", "")
            identity = _identity(meta.get("projectName"), meta.get("projectUuid"),
                                 meta.get("boardName"), uuid or meta.get("documentUuid"),
                                 domain, _sha256(raw), name)
            title = doc_meta.get("title") or meta.get("title", "")
            units = doc_meta.get("unit") or doc_meta.get("units")
            if domain == "PCB":
                ir.add(build_pcb_document("PCB", uuid, records, identity=identity,
                                          title=title, units_hint=units,
                                          version=str(doc_meta.get("version", "unknown")),
                                          footprints=ir.footprints))
            elif domain == "SYMBOL":
                for sym_uuid, pins in parse_symbols(raw).items():
                    ir.symbols[sym_uuid or uuid] = pins
            elif domain == "FOOTPRINT":
                for fp_uuid, pads in parse_footprints(raw).items():
                    ir.footprints[fp_uuid or uuid] = pads
            elif domain in ("SCH", "SCH_PAGE"):
                ir.add(build_sch_document("SCH_PAGE", uuid, records, identity=identity,
                                          title=title, symbols=ir.symbols,
                                          version=str(doc_meta.get("version", "unknown"))))
            else:
                ir.warnings.append(f"{name} 中的 {domain} 文档未纳入诊断。")
    # Symbols and footprints may arrive after the pages that reference them.
    for doc in ir.documents:
        if doc.domain in ("SCH", "SCH_PAGE"):
            _resolve_schematic_pins(doc, ir.symbols)
        elif doc.domain == "PCB" and ir.footprints:
            _attach_pad_positions(doc, ir.footprints)
    name_schematic_nets_from_pcb(ir)
    ir.warnings.extend(ir.cross_board_warnings())
    return ir


def parse_files(files, meta_by_name: dict | None = None) -> BoardIR:
    """Parse a mixed upload list ``[(name, raw), ...]`` into one :class:`BoardIR`."""
    meta_by_name = meta_by_name or {}
    merged = BoardIR()
    symbols, footprints = {}, {}
    pending = []
    for name, raw in files:
        suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if suffix in (".epro", ".epro2") or (
                suffix == ".eprj3" and zipfile.is_zipfile(io.BytesIO(raw))):
            sub = parse_epro(name, raw)
            symbols.update(sub.symbols)
            footprints.update(sub.footprints)
            pending.extend(sub.documents)
            merged.warnings.extend(sub.warnings)
            merged.project = sub.project or merged.project
        elif suffix == ".eprj3":
            try:
                manifest = json.loads(_decode(raw))
            except json.JSONDecodeError as exc:
                raise ParseError(f"{name} 不是有效的工程索引") from exc
            merged.project = manifest
        elif suffix in DESIGN_SUFFIXES:
            sub = parse_document(name, raw, meta_by_name.get(name))
            symbols.update(sub.symbols)
            footprints.update(sub.footprints)
            pending.extend(sub.documents)
            merged.warnings.extend(sub.warnings)
    merged.symbols, merged.footprints = symbols, footprints
    # Bind anonymous directory-format pages using the .eprj3 manifest when one
    # was uploaded in the same round.
    if isinstance(merged.project, dict) and isinstance(merged.project.get("profile"), dict):
        profile = merged.project["profile"]
        proj_name = merged.project.get("name") or merged.project.get("title")
        proj_uuid = merged.project.get("uuid") or (
            "eprj3-" + _sha256(json.dumps(profile, sort_keys=True).encode())[:24])
        board_by_doc = {}
        boards = profile.get("boards") or {}
        sheets_map = profile.get("sheets") or {}
        for b_id, b_info in boards.items():
            if not isinstance(b_info, dict):
                continue
            b_name = b_info.get("name") or b_info.get("title") or b_id
            if b_info.get("pcb"):
                board_by_doc[b_info["pcb"]] = b_name
            sch_id = b_info.get("schematic")
            if sch_id:
                board_by_doc[sch_id] = b_name
                for s_id, s_info in sheets_map.items():
                    if isinstance(s_info, dict) and s_info.get("schematic") == sch_id:
                        board_by_doc[s_id] = b_name
                        if s_info.get("uuid"):
                            board_by_doc[s_info["uuid"]] = b_name
        for doc in pending:
            ident = doc.identity or {}
            if ident.get("project_uuid") or ident.get("board_name"):
                continue
            matched_board = board_by_doc.get(doc.uuid)
            if matched_board:
                ident["project_name"] = _clean_id(proj_name)
                ident["project_uuid"] = _clean_id(proj_uuid)
                ident["board_name"] = _clean_id(matched_board)
                doc.identity = ident
                for comp in doc.components.values():
                    comp.board = ident["board_name"]
    for doc in pending:
        if doc.domain in ("SCH", "SCH_PAGE"):
            _resolve_schematic_pins(doc, symbols)
        elif doc.domain == "PCB" and footprints:
            _attach_pad_positions(doc, footprints)
        merged.add(doc)
    name_schematic_nets_from_pcb(merged)
    merged.warnings.extend(merged.cross_board_warnings())
    merged.warnings = list(dict.fromkeys(w for w in merged.warnings if w))
    return merged


def parse_path(path) -> BoardIR:
    """Parse a design file or folder from disk."""
    from pathlib import Path
    path = Path(path)
    if path.is_dir():
        files = [(p.name, p.read_bytes()) for p in sorted(path.rglob("*"))
                 if p.is_file() and p.suffix.lower() in DESIGN_SUFFIXES]
        if not files:
            raise ParseError(f"{path} 中没有可读的设计文件")
        return parse_files(files)
    return parse_files([(path.name, path.read_bytes())])


# --------------------------------------------------------------------------- #
# Summaries
# --------------------------------------------------------------------------- #
def ordered(items, query, limit):
    """Identifiers mentioned in the symptom come first."""
    def weight(item):
        return any(re.search(r"(?<![A-Za-z0-9_])" + re.escape(str(token))
                             + r"(?![A-Za-z0-9_])", query, re.I)
                   for token in (item.get("ref"), item.get("net")) if token)
    return sorted(items, key=weight, reverse=True)[:limit]


def net_topology(doc: Document, net: str, ir: BoardIR | None = None) -> dict:
    """Trace/via/pour geometry for one net on one PCB document."""
    units = doc.units if doc.units != "unknown" else "unit"
    traces = [t for t in doc.traces if t.net == net]
    vias = [v for v in doc.vias if v.net == net]
    ground_vias = [v for v in doc.vias if v.net and GROUND_NET.match(v.net)]
    arcs = [t for t in traces if t.arc_angle is not None]
    straights = [t for t in traces if t.arc_angle is None]
    # Straight and arc lengths are reported separately; they are never added
    # into one "total length" that would hide which part is curved.
    straight_total = sum(t.length for t in straights)
    arc_total = sum(t.length for t in arcs)
    layers = sorted({t.layer for t in traces if t.layer})
    longest = sorted(traces, key=lambda t: t.length, reverse=True)[:3]
    transitions = []
    for via in vias[:8]:
        nearby = min(((math.dist((via.x, via.y), (g.x, g.y)), g.id)
                      for g in ground_vias if g.id != via.id), default=None)
        transitions.append({
            "id": via.id, f"xy_{units}": [via.x, via.y],
            f"nearest_ground_via_{units}": round(nearby[0], 2) if nearby else None,
            "ground_via_id": nearby[1] if nearby else None,
            "ground_net": next((g.net for g in ground_vias if g.id == nearby[1]), None)
            if nearby else None,
        })
    pours = [p for p in doc.pours if p.get("net") == net]
    # Count actual via layer transitions: a via counts as a transition when
    # traces on at least two distinct layers touch its coordinate.
    via_transitions = 0
    for via in vias:
        tol = max(EPSILON * 2, (via.diameter or 20.0) * 0.6)
        touched_layers = set()
        for trace in traces:
            if not trace.layer:
                continue
            if math.dist((via.x, via.y), trace.start) <= tol \
                    or math.dist((via.x, via.y), trace.end) <= tol:
                touched_layers.add(trace.layer)
        if len(touched_layers) >= 2:
            via_transitions += 1
    if via_transitions == 0 and len(layers) > 1 and vias:
        via_transitions = min(len(layers) - 1, len(vias))
    widths = [t.width for t in traces if isinstance(t.width, (int, float)) and t.width > 0]
    min_width = round(min(widths), 3) if widths else None
    ground_pour_layers = sorted({p.get("layer") for p in doc.pours
                                 if p.get("net") and GROUND_NET.match(p["net"]) and p.get("layer")})
    has_board_ground = any(p.get("net") and GROUND_NET.match(p["net"]) for p in doc.pours)
    has_same_layer_ground = bool(set(layers) & set(ground_pour_layers)) if layers else has_board_ground
    narrow_threshold = (NARROW_POWER_MIL if doc.units == "mil"
                        else NARROW_POWER_MM if doc.units == "mm" else None)
    narrow_power_trace = bool(
        min_width is not None and narrow_threshold is not None
        and SUPPLY_RAIL_NET.match(net) and min_width < narrow_threshold
    )
    return {
        "net": net,
        f"straight_total_{units}": round(straight_total, 2),
        f"arc_total_{units}": round(arc_total, 2),
        f"min_width_{units}": min_width,
        "narrow_power_trace": narrow_power_trace,
        "line_count": len(straights),
        "arc_count": len(arcs),
        "via_count": len(vias),
        "layers": layers,
        "layer_transitions": via_transitions,
        "longest_segments": [t.as_dict(units) for t in longest],
        "vias": transitions,
        "pours": pours,
        "has_pour": bool(pours),
        "ground_pour_layers": ground_pour_layers,
        "has_same_layer_ground_pour": has_same_layer_ground,
        "has_ground_reference": has_board_ground,
        "units_declared": doc.units != "unknown",
    }


def decoupling_hints(doc: Document, ir: BoardIR | None = None) -> list:
    """Distance from each IC power pin to the nearest usable decoupling capacitor.

    A capacitor only counts when it is actually populated (not DNP) and its
    other pad sits on a ground net — otherwise it cannot decouple anything.
    When the document unit could not be detected no distance threshold is
    applied at all, because a "mil" limit on an unknown unit is meaningless.
    """
    units = doc.units if doc.units != "unknown" else "unit"
    if doc.units == "mil":
        threshold = DECOUPLING_HINT_MIL
    elif doc.units == "mm":
        threshold = DECOUPLING_HINT_MM
    else:
        threshold = None
    caps = [c for c in doc.components.values()
            if (c.ref or "").upper().startswith("C") and not c.dnp]
    hints = []
    for comp in doc.components.values():
        ref = (comp.ref or "").upper()
        if not ref.startswith(("U", "Q", "D", "L")):
            continue
        for pin, pad in comp.pads.items():
            net = pad.get("net")
            if not net or not POWER_NODES.match(net) or not pad.get("xy"):
                continue
            best = None
            for cap in caps:
                if cap.id == comp.id:
                    continue
                for cap_pin, cap_pad in cap.pads.items():
                    if cap_pad.get("net") != net or not cap_pad.get("xy"):
                        continue
                    other = next((p for n, p in cap.pads.items() if n != cap_pin), None)
                    if not other or not other.get("net") \
                            or not GROUND_NET.match(other["net"]):
                        continue
                    distance = math.dist(pad["xy"], cap_pad["xy"])
                    if best is None or distance < best[0]:
                        best = (distance, cap.ref, cap_pin)
            if threshold is None:
                risk = "unknown_units"
            elif best is None:
                risk = "none"
            else:
                risk = "far" if best[0] > threshold else "near"
            hints.append({
                "ic": comp.ref or comp.id, "ic_pin": pin, "net": net,
                "is_supply_rail": bool(SUPPLY_RAIL_NET.match(net)),
                "document_uuid": doc.uuid, "board": (doc.identity or {}).get("board_name"),
                "nearest_cap": best[1] if best else None,
                "nearest_cap_pin": best[2] if best else None,
                f"distance_{units}": round(best[0], 2) if best else None,
                "risk": risk,
                "threshold_applied": threshold,
                "note": "几何线索，不等于寄生参数或规格判定；"
                        "仅统计未标 DNP 且另一端接地的电容。",
            })
    return hints


def pcb_connectivity_hints(doc: Document) -> dict:
    """Detect PCB nets with multiple pads that lack traces/pours or split islands.

    * ``unrouted_nets``: deterministic — a non-ground net has >= 2 PCB pads,
      zero traces, and zero pours (a classic missing ratline / unrouted net).
    * ``possible_open_nets``: geometric clue — when pad coordinates have high
      confidence (>= 0.5) and the net has no pour, pads do not belong to one
      connected component of traces + vias.
    """
    pads_by_net: dict[str, list[dict]] = defaultdict(list)
    for comp in doc.components.values():
        for pin, pad in comp.pads.items():
            net = pad.get("net")
            if not net or GROUND_NET.match(net):
                continue
            pads_by_net[net].append({
                "ref": comp.ref or comp.id, "pin": pin,
                "xy": tuple(pad["xy"]) if pad.get("xy") else None,
            })
    traces_by_net: dict[str, list[Trace]] = defaultdict(list)
    for trace in doc.traces:
        if trace.net:
            traces_by_net[trace.net].append(trace)
    vias_by_net: dict[str, list[Via]] = defaultdict(list)
    for via in doc.vias:
        if via.net:
            vias_by_net[via.net].append(via)
    poured_nets = {p.get("net") for p in doc.pours if p.get("net")}

    tol = 15.0 if doc.units == "mil" else (0.38 if doc.units == "mm" else 1.0)
    unrouted = []
    possible_open = []
    for net, pads in sorted(pads_by_net.items()):
        if len(pads) < 2:
            continue
        traces = traces_by_net.get(net, [])
        vias = vias_by_net.get(net, [])
        has_pour = net in poured_nets
        if not traces and not has_pour:
            # Put two distinct components first. Probing two internally bonded
            # pins of the same MOSFET cannot establish continuity to the load.
            other = next((i for i, pad in enumerate(pads) if pad["ref"] != pads[0]["ref"]), None)
            if other is not None:
                pads[1], pads[other] = pads[other], pads[1]
            unrouted.append({
                "net": net,
                "pads": [f"{p['ref']}-{p['pin']}" for p in pads[:12]],
                "pad_count": len(pads),
                "document_uuid": doc.uuid,
                "board": (doc.identity or {}).get("board_name"),
                "note": "同网络存在多个 PCB 焊盘但未检出任何走线或铺铜（疑似漏布线/未连飞线）。",
            })
            continue
        if has_pour or (doc.pad_confidence is None or doc.pad_confidence < 0.5):
            continue
        located_pads = [p for p in pads if p["xy"] is not None]
        if len(located_pads) < 2:
            continue
        uf = _Union()
        nodes = []
        for idx, p in enumerate(located_pads):
            key = ("pad", idx)
            nodes.append((key, p["xy"]))
        for idx, t in enumerate(traces):
            ka, kb = ("ts", idx), ("te", idx)
            uf.union(ka, kb)
            nodes.append((ka, t.start))
            nodes.append((kb, t.end))
        for idx, v in enumerate(vias):
            kv = ("via", idx)
            nodes.append((kv, (v.x, v.y)))
        for i in range(len(nodes)):
            ki, pi = nodes[i]
            for j in range(i + 1, len(nodes)):
                kj, pj = nodes[j]
                if math.dist(pi, pj) <= tol:
                    uf.union(ki, kj)
        # Also connect pads/vias sitting on the interior of a trace segment.
        for t_idx, t in enumerate(traces):
            ka = ("ts", t_idx)
            for k, pt in nodes:
                if k[0] == "t":
                    continue
                if _point_on_segment(pt, t.start, t.end, eps=tol):
                    uf.union(ka, k)
        roots = {uf.find(("pad", idx)) for idx in range(len(located_pads))}
        if len(roots) > 1:
            possible_open.append({
                "net": net,
                "pads": [f"{p['ref']}-{p['pin']}" for p in located_pads[:12]],
                "islands": len(roots),
                "document_uuid": doc.uuid,
                "board": (doc.identity or {}).get("board_name"),
                "note": "几何连通图提示该网络焊盘分属多个不连通岛，需结合铺铜/实物导通测试核实。",
            })
    return {"unrouted_nets": unrouted, "possible_open_nets": possible_open}


def _edit_distance_one(a: str, b: str) -> bool:
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) == 1
    short, long = (a, b) if len(a) < len(b) else (b, a)
    i = j = diffs = 0
    while i < len(short) and j < len(long):
        if short[i] == long[j]:
            i += 1
            j += 1
        else:
            diffs += 1
            if diffs > 1:
                return False
            j += 1
    return True


_NET_ALIAS_PAIRS = (
    ("3V3", "3.3V"), ("3V3", "+3V3"), ("3V3", "+3.3V"), ("3V3", "3V3_OUT"),
    ("5V", "+5V"), ("5V", "5V0"), ("VCC", "VDD"),
    ("NRST", "RESET"), ("NRST", "RST"), ("RESET", "RST"),
    ("TX", "TXD"), ("RX", "RXD"), ("SDA", "I2C_SDA"), ("SDA", "IIC_SDA"),
    ("SCL", "I2C_SCL"), ("SCL", "IIC_SCL"),
)
_INDEXED_NET = re.compile(r"^([A-Za-z_]+?)(\d+)$")


def similar_net_candidates(nets: list[str], pin_counts: dict[str, list[str]]) -> list[dict]:
    """Surface near-miss / typo net pairs that could cause silent disconnects.

    Never auto-merges nets; only reports candidates for human/agent verification.
    """
    clean = sorted({n for n in nets if n and not GROUND_NET.match(n) and not n.startswith("$")})
    out = []
    seen = set()

    def _norm(name: str) -> str:
        s = name.upper().replace(".", "").replace("-", "").replace("_", "").lstrip("+")
        s = re.sub(r"^(?:IIC|I2C)", "I2C", s)
        s = re.sub(r"^USART", "UART", s)
        return s

    for i in range(len(clean)):
        a = clean[i]
        au = a.upper()
        an = _norm(a)
        for j in range(i + 1, len(clean)):
            b = clean[j]
            bu = b.upper()
            bn = _norm(b)
            # PA11 and PB11 are different MCU ports, even with low fan-out.
            if (re.fullmatch(r"P[A-K](?:1[0-5]|[0-9])", au)
                    and re.fullmatch(r"P[A-K](?:1[0-5]|[0-9])", bu)):
                continue
            # Ignore deliberate indexed siblings like LED1/LED2, PA0/PA1, CH1/CH2, D0/D1.
            ma, mb = _INDEXED_NET.match(au), _INDEXED_NET.match(bu)
            if ma and mb and ma.group(1) == mb.group(1) and ma.group(2) != mb.group(2):
                continue
            reason = None
            if an == bn and au != bu:
                reason = "网名归一化一致（标点/前缀差异，疑似误拼写导致未连）"
            elif (au, bu) in _NET_ALIAS_PAIRS or (bu, au) in _NET_ALIAS_PAIRS:
                reason = "常见同义网名混用（疑似不同图页/模块命名不统一）"
            elif len(an) >= 4 and len(bn) >= 4 and _edit_distance_one(an, bn):
                # Require at least one net to have low fanout (<= 2 pins) to curb noise.
                fa = len(pin_counts.get(a, ()))
                fb = len(pin_counts.get(b, ()))
                if min(fa, fb) <= 2:
                    reason = "网名仅差 1 个字符且含低扇出网络（疑似拼写错误导致断连）"
            if reason and (a, b) not in seen:
                seen.add((a, b))
                out.append({
                    "net_a": a, "net_b": b,
                    "pins_a": pin_counts.get(a, [])[:6],
                    "pins_b": pin_counts.get(b, [])[:6],
                    "reason": reason,
                })
    return out[:12]


def summarize_document(doc: Document, query: str, *, components=80, nets=50, wires=65) -> dict:
    """Compact page summary kept backward compatible with the previous shape."""
    units = doc.units if doc.units != "unknown" else "unit"
    parts = [c.as_dict() for c in doc.components.values()]
    page = {"domain": doc.domain, "uuid": doc.uuid, "title": doc.title,
            "identity": doc.identity, "units": doc.units,
            "format_version": doc.format_version,
            "components_total": len(parts),
            "components": ordered(parts, query, components),
            "ambiguous_refs": sorted({c.ref for c in doc.components.values()
                                      if c.ref and len([1 for o in doc.components.values()
                                                        if o.ref == c.ref]) > 1}),
            "unresolved_pins": [
                {"ref": c.ref or c.id, "id": c.id, **item}
                for c in doc.components.values() for item in c.unresolved_pins][:200],
            "warnings": list(doc.warnings)}
    if doc.domain == "PCB":
        net_entries = []
        hints = decoupling_hints(doc)
        for net in sorted(doc.net_names()):
            entry = net_topology(doc, net)
            entry["decoupling"] = [h for h in hints if h["net"] == net][:8]
            net_entries.append(entry)
        page.update(nets_total=len(net_entries),
                    routing=ordered(net_entries, query, nets),
                    pad_position_confidence=doc.pad_confidence)
    else:
        wire_entries = [{"net": w.get("net"), "id": w["id"],
                         "segments": [list(a) + list(b) for a, b in w["segments"][:6]]}
                        for w in doc.wires]
        page.update(wires_total=len(wire_entries),
                    wires=ordered(wire_entries, query, wires),
                    net_labels=doc.labels[:60])
    return page


def summarize_design(raw: bytes, query: str) -> list:
    """Legacy entry point: one source document → one page summary."""
    ir = BoardIR()
    name = "source.esch2"
    if _is_v2(raw):
        domain, _, _ = _read_v2(raw)
        name = "source.epcb2" if domain == "PCB" else "source.esch2"
    sub = parse_document(name, raw)
    ir.symbols.update(sub.symbols)
    ir.footprints.update(sub.footprints)
    for doc in sub.documents:
        ir.add(doc)
    ir.warnings.extend(sub.warnings)
    if not ir.documents:
        raise ParseError("工程源中没有可读的原理图页或 PCB 文档")
    return [summarize_document(doc, query) for doc in ir.documents]
