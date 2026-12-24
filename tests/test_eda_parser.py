import io
import json
import unittest
import zipfile
from pathlib import Path

from board_agent.eda_parser import (AmbiguousDesignator, ParseError, parse_document,
                                    parse_epro, parse_files, parse_path, transform)

ROOT = Path(__file__).resolve().parent.parent
TPS = ROOT / "参考工程/TPS54331-DCDC/ProPrj_TPS54331降压 DCDC 3.3V_2026-12-07.epro"
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"


def row(kind, value, oid="1", ticket=None):
    header = {"type": kind, "id": oid}
    if ticket is not None:
        header["ticket"] = ticket
    body = json.dumps(value) if value is not None else ""
    return json.dumps(header) + "||" + body + "|\n"


def v2(rows):
    return "".join(json.dumps(r) + "\n" for r in rows).encode("utf-8")


class V3RecordTests(unittest.TestCase):
    def test_ticket_order_keeps_the_later_revision(self):
        line = dict(netName="EN", startX=0, startY=0, endX=3, endY=4, width=5, layerId=1)
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "u", "unit": "mil"})
               + row("LINE", {**line, "width": 40}, "a", ticket=2)
               + row("LINE", {**line, "width": 5}, "a", ticket=1)
               + row("LINE", {**line, "width": 9}, "a", ticket=2)).encode()
        ir = parse_document("board.epcb2", raw)
        doc = ir.documents[0]
        self.assertEqual(len(doc.traces), 1)
        self.assertEqual(doc.traces[0].width, 9)

    def test_empty_null_and_empty_string_bodies_delete_the_record(self):
        line = dict(netName="EN", startX=0, startY=0, endX=3, endY=4, width=5, layerId=1)
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "u", "unit": "mil"})
               + row("LINE", line, "gone")
               + row("LINE", None, "gone")           # empty body
               + row("LINE", line, "nulled")
               + row("LINE", "null", "nulled")        # JSON null
               + row("LINE", line, "blanked")
               + row("LINE", '""', "blanked")         # JSON empty string
               + row("LINE", line, "live")).encode()
        doc = parse_document("board.epcb2", raw).documents[0]
        self.assertEqual([t.id for t in doc.traces], ["live"])

    def test_delete_doc_voids_the_whole_document(self):
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "dead", "unit": "mil"})
               + row("LINE", dict(netName="EN", startX=0, startY=0, endX=1, endY=1,
                                  width=5, layerId=1), "a")
               + row("DELETE_DOC", {"isDelete": True, "uuid": "dead"})
               + row("DOCHEAD", {"docType": "PCB", "uuid": "alive", "unit": "mil"})
               + row("LINE", dict(netName="VCC", startX=0, startY=0, endX=1, endY=1,
                                  width=5, layerId=1), "b")).encode()
        ir = parse_document("board.epcb2", raw)
        self.assertEqual([d.uuid for d in ir.documents], ["alive"])
        self.assertEqual(ir.documents[0].traces[0].net, "VCC")

    def test_unknown_units_are_not_labelled_mil(self):
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "u"})
               + row("LINE", dict(netName="EN", startX=0, startY=0, endX=3, endY=4,
                                  width=5, layerId=1), "a")).encode()
        doc = parse_document("board.epcb2", raw).documents[0]
        self.assertEqual(doc.units, "unknown")
        self.assertTrue(any("单位" in w for w in doc.warnings))

    def test_v2_records_without_body_are_accepted(self):
        raw = v2([["DOCTYPE", "PCB", "1.8"], ["CANVAS", 0, 0, "mil", 5, 5, 5, 5, 1, 1, 2, 0, 5]])
        ir = parse_document("board.epcb", raw)
        self.assertEqual(ir.documents[0].units, "mil")

    def test_truncated_v3_record_is_rejected(self):
        with self.assertRaises(ParseError):
            parse_document("board.epcb2", b'{"type":"LINE","id":"a"}\n')


class SchematicGeometryTests(unittest.TestCase):
    def _page(self, rotation, mirror, wire, pin=(10, 0), net="VCC"):
        symbol = (row("DOCHEAD", {"docType": "SYMBOL", "uuid": "sym1"})
                  + row("PIN", {"x": pin[0], "y": pin[1], "partId": "1"}, "p1")
                  + row("ATTR", {"parentId": "p1", "key": "Pin Number", "value": "1"}, "a1"))
        page = (row("DOCHEAD", {"docType": "SCH_PAGE", "uuid": "page1"})
                + row("COMPONENT", {"x": 100, "y": 100, "rotation": rotation,
                                    "isMirror": mirror, "partId": "1",
                                    "attrs": {"Designator": "U1", "Symbol": "sym1"}}, "c1")
                + row("LINE", {"lineGroup": "w1", "startX": wire[0][0], "startY": wire[0][1],
                               "endX": wire[1][0], "endY": wire[1][1]}, "l1")
                + row("ATTR", {"parentId": "w1", "key": "NET", "value": net}, "a2"))
        return [("lib.esym", symbol.encode()), ("page.esch2", page.encode())]

    def test_rotation_90_maps_the_pin_clockwise(self):
        ir = parse_files(self._page(90, False, ((100, 110), (140, 110))))
        comp = ir.documents[0].components["c1"]
        self.assertEqual(comp.pins, {"1": "VCC"})
        self.assertEqual(comp.unresolved_pins, [])

    def test_horizontal_mirror_flips_the_pin(self):
        ir = parse_files(self._page(0, True, ((90, 100), (60, 100))))
        comp = ir.documents[0].components["c1"]
        self.assertEqual(comp.pins, {"1": "VCC"})

    def test_t_junction_connects_a_pin_in_the_middle_of_a_segment(self):
        ir = parse_files(self._page(0, False, ((110, 100), (160, 100))))
        comp = ir.documents[0].components["c1"]
        self.assertEqual(comp.pins, {"1": "VCC"})

    def test_unresolved_pin_is_reported_not_dropped(self):
        ir = parse_files(self._page(0, False, ((300, 300), (340, 300))))
        comp = ir.documents[0].components["c1"]
        self.assertEqual(comp.pins, {})
        self.assertEqual(comp.unresolved_pins[0]["pin"], "1")

    def test_transform_matches_the_documented_convention(self):
        self.assertEqual(transform(10, 0, 100, 100, 90, False), (100, 110))
        self.assertEqual(transform(10, 0, 100, 100, 0, True), (90, 100))


class RealProjectTests(unittest.TestCase):
    def test_both_projects_parse_components_pins_and_traces(self):
        for path in (TPS, STM):
            ir = parse_path(path)
            pcb = [d for d in ir.documents if d.domain == "PCB"][0]
            self.assertGreater(len(pcb.components), 10)
            self.assertGreater(len(pcb.traces), 10)
            self.assertGreater(len(pcb.vias), 1)
            self.assertEqual(pcb.units, "mil")
            resolved = sum(1 for c in ir.components() for n in c.pins.values() if n)
            self.assertGreater(resolved, 50)

    def test_duplicate_designator_raises_instead_of_silently_overwriting(self):
        ir = parse_path(TPS)
        matches = ir.pads_for("-", "1")
        self.assertEqual({m["net"] for m in matches}, {"GND", "VOUT"})
        with self.assertRaises(AmbiguousDesignator) as caught:
            ir.resolve_pad("-", "1")
        self.assertEqual(len(caught.exception.ambiguous_matches), 2)
        self.assertIn("e228", str(caught.exception))

    def test_unknown_pad_is_rejected(self):
        ir = parse_path(STM)
        with self.assertRaises(ValueError):
            ir.resolve_pad("H4", "999")

    def test_two_boards_in_one_archive_stay_isolated(self):
        ir = parse_path(TPS)
        self.assertEqual(set(ir.board_names()), {"2.0", "TPS5433 降压 错误"})
        for comp in ir.components():
            if comp.board != "2.0":
                continue
            pcb = [c for c in ir.find(comp.ref or "")
                   if c.domain == "PCB" and c.board == "2.0"]
            if len(pcb) != 1:
                continue
            for pin, net in comp.pins.items():
                pad_net = (pcb[0].pads.get(pin) or {}).get("net")
                if net and pad_net:
                    self.assertEqual(net, pad_net, f"{comp.ref}-{pin}")

    def test_cross_board_upload_raises_a_warning(self):
        tps = parse_path(TPS)
        stm = parse_path(STM)
        merged = parse_files([("a.epro", TPS.read_bytes()), ("b.epro", STM.read_bytes())])
        self.assertTrue(merged.cross_board())
        self.assertTrue(any("CROSS_BOARD_WARNING" in w for w in merged.warnings))
        self.assertFalse(tps.cross_board())
        self.assertFalse(stm.cross_board())

    def test_arc_length_and_ground_via_lookup(self):
        ir = parse_path(STM)
        pcb = [d for d in ir.documents if d.domain == "PCB"][0]
        arcs = [t for t in pcb.traces if t.arc_angle is not None]
        self.assertTrue(arcs)
        self.assertGreater(arcs[0].length, 0)
        from board_agent.eda_parser import GROUND_NET, net_topology
        self.assertTrue(GROUND_NET.match("VSS"))
        self.assertTrue(GROUND_NET.match("AGND"))
        self.assertTrue(GROUND_NET.match("GND_POWER"))
        entry = net_topology(pcb, "GND")
        self.assertIn("arc_total_mil", entry)
        self.assertIn("has_pour", entry)

    def test_epro_can_be_parsed_from_bytes(self):
        ir = parse_epro("x.epro", TPS.read_bytes())
        self.assertTrue(ir.documents)

    def test_zip_without_project_json_is_rejected(self):
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("PCB/a.epcb", "[]")
        with self.assertRaises(ParseError):
            parse_epro("broken.epro", buffer.getvalue())


if __name__ == "__main__":
    unittest.main()
