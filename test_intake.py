import base64
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image
import pymupdf

from board_agent.eda_bridge import build_ir, locate_commands, queue_locate
from board_agent.eda_pair import pair, reset
from board_agent.intake import extract, review, uploads, wave
from board_agent.providers import ScriptedProvider
from board_agent.session import SessionStore


def row(kind, value, oid="1"):
    return json.dumps({"type": kind, "id": oid}) + "||" + \
        (json.dumps(value) if value is not None else "") + "|\n"


class IntakeTest(unittest.TestCase):
    def test_project_sections_and_deleted_geometry(self):
        data = row("DOCHEAD", {"docType": "FOOTPRINT"}) + row("COMPONENT", {})
        data += row("DOCHEAD", {"docType": "PCB", "uuid": "test", "unit": "mil"})
        line = dict(netName="EN", startX=0, startY=0, endX=3, endY=4, width=5, layerId=1)
        data += row("LINE", line, "expired") + row("LINE", None, "expired") \
            + row("LINE", line, "live")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("pcb/Board.epcb2", data)
        files = uploads([{"name": "board.zip", "data": base64.b64encode(buf.getvalue())}])
        evidence, _, _ = extract("EN", files, [])
        net = evidence[1]["detail"][0]["routing"][0]
        self.assertEqual(net["straight_total_mil"], 5)
        self.assertEqual(net["longest_segments"][0]["id"], "live")

    def test_pdf_and_photo_citations(self):
        photo = io.BytesIO()
        Image.new("RGB", (80, 60)).save(photo, "PNG")
        with pymupdf.open() as pdf:
            pdf.new_page()
            pdf.new_page().insert_text((20, 50), "C4 required")
            pdf_bytes = pdf.tobytes()
        facts, images, warning = extract("", [("board.png", photo.getvalue()),
                                              ("bom.pdf", pdf_bytes)],
                                         [2], {"board.png": "右下"})
        self.assertEqual([i["name"] for i in images], ["E1", "E1-ROI", "E2-P2"])
        self.assertTrue(any("C4 required" in str(x["detail"]) for x in facts))
        self.assertTrue(warning)

    def test_unresolved_manifest_and_csv(self):
        _, _, warnings = extract("", [("board.eprj3", b'{"profile":{}}')], [])
        self.assertEqual(len(warnings), 2)
        result = wave(b"time_us,voltage_V\n1,3\n2,3.5\n3,3.25\n")
        self.assertEqual(result["channels"][0]["peak_to_peak"], 0.5)
        with self.assertRaises(ValueError):
            wave(b"time,ch\n1,4\n0,5")

    def test_csv_without_units_is_flagged(self):
        result = wave(b"time,ch\n1,4\n2,5\n")
        self.assertTrue(result["missing_units"])

    def test_model_cannot_cite_an_unsubmitted_file(self):
        hypothesis = dict.fromkeys(["category", "observation", "repair", "revision",
                                   "verify"], "x")
        hypothesis.update({"status": "hypothesis", "confidence": "low",
                           "location": {"label": "R7-1"}, "evidence": ["E9"],
                           "counter_evidence": "无"})
        bad = json.dumps(dict(summary="x", conclusion_status="hypothesis",
                             checks=[{"id": "c", "instruction": "x",
                                      "expected_if_true": "x",
                                      "expected_if_false": "x", "evidence": ["E0"]}],
                             hypotheses=[hypothesis],
                             out_of_scope_notes=[], model_trace={}))
        provider = ScriptedProvider([{"text": bad}, {"text": bad}])
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(RuntimeError):
                review(dict(description="无输出", strict=True), provider=provider,
                       session_store=SessionStore(Path(folder)))

    def test_review_falls_back_to_offline_when_the_model_fails(self):
        provider = ScriptedProvider([])
        with tempfile.TemporaryDirectory() as folder:
            result = review(dict(description="上电无输出", mode="offline"),
                            provider=provider, session_store=SessionStore(Path(folder)))
        self.assertEqual(result["engine"], "offline")
        self.assertEqual(result["report"]["model_trace"]["mode"], "offline")
        self.assertTrue(result["report"]["checks"])


class PairingTest(unittest.TestCase):
    def setUp(self):
        reset()

    def test_document_is_kept_until_acknowledged(self):
        code = pair("start", {})["code"]
        self.assertTrue(pair("receive", {"code": code})["pending"])
        pair("send", {"code": code, "source": row("DOCHEAD", {"docType": "PCB"}),
                      "type": 3, "uuid": "abcd"})
        first = pair("receive", {"code": code})
        self.assertEqual(first["name"], "EDA-abcd.epcb2")
        # A dropped response must not lose the page: it is still there.
        again = pair("receive", {"code": code})
        self.assertEqual(again["id"], first["id"])
        pair("ack", {"code": code, "ids": [first["id"]]})
        self.assertTrue(pair("receive", {"code": code})["pending"])

    def test_several_documents_share_one_code(self):
        code = pair("start", {})["code"]
        pair("send", {"code": code, "source": row("DOCHEAD", {"docType": "PCB"}),
                      "type": 3, "uuid": "aaaa", "projectUuid": "p1",
                      "projectName": "Demo", "boardName": "Board1", "title": "PCB1"})
        pair("send", {"code": code, "source": row("DOCHEAD", {"docType": "SCH"}),
                      "type": 1, "uuid": "bbbb", "projectUuid": "p1",
                      "projectName": "Demo", "boardName": "Board1", "title": "P1"})
        status = pair("status", {"code": code})
        self.assertEqual(status["documents"], 2)
        self.assertEqual(status["project"]["boardName"], "Board1")

    def test_a_second_project_cannot_join_the_same_code(self):
        code = pair("start", {})["code"]
        pair("send", {"code": code, "source": row("DOCHEAD", {"docType": "PCB"}),
                      "type": 3, "uuid": "aaaa", "projectUuid": "p1"})
        with self.assertRaises(ValueError):
            pair("send", {"code": code, "source": row("DOCHEAD", {"docType": "PCB"}),
                          "type": 3, "uuid": "bbbb", "projectUuid": "p2"})

    def test_invalid_payload_is_rejected(self):
        code = pair("start", {})["code"]
        with self.assertRaises(ValueError):
            pair("send", {"code": code, "source": "not a document", "type": 3,
                          "uuid": "abcd"})
        with self.assertRaises(ValueError):
            pair("send", {"code": code, "source": row("DOCHEAD", {"docType": "PCB"}),
                          "type": 3, "uuid": "bad-uuid"})
        with self.assertRaises(ValueError):
            pair("receive", {"code": "nope"})

    def test_locate_commands_are_queued_and_polled(self):
        code = pair("start", {})["code"]
        self.assertTrue(pair("poll", {"code": code})["pending"])
        pair("locate", {"code": code, "documentUuid": "abcd", "documentType": 3,
                        "ref": "R7", "net": "EN", "objectIds": ["e1"],
                        "summary": "漏件疑点"})
        polled = pair("poll", {"code": code})
        self.assertEqual(polled["command"]["action"], "locate")
        self.assertEqual(polled["command"]["ref"], "R7")
        self.assertTrue(pair("poll", {"code": code})["pending"])

    def test_locate_requires_a_target(self):
        code = pair("start", {})["code"]
        with self.assertRaises(ValueError):
            pair("locate", {"code": code, "ref": "R7"})


class BridgeTest(unittest.TestCase):
    def setUp(self):
        reset()

    def test_documents_from_the_plugin_carry_board_identity(self):
        code = pair("start", {})["code"]
        pcb = (row("DOCHEAD", {"docType": "PCB", "uuid": "doc1", "unit": "mil"})
               + row("COMPONENT", {"x": 0, "y": 0, "attrs": {"Designator": "R7"}}, "c1")
               + row("PAD_NET", {"padNet": "EN", "padId": "p1"}, json.dumps([0, "c1", "1"])))
        pair("send", {"code": code, "source": pcb, "type": 3, "uuid": "doc1",
                      "projectUuid": "p1", "projectName": "Demo", "boardName": "Board1",
                      "title": "PCB1"})
        from board_agent.eda_bridge import pairing_documents
        documents = pairing_documents(code)
        self.assertEqual(len(documents), 1)
        ir = build_ir(documents)
        self.assertEqual(ir.board_names(), ["Board1"])
        self.assertEqual(ir.documents[0].components["c1"].ref, "R7")

    def test_locate_commands_are_derived_from_a_report(self):
        report = {"hypotheses": [{
            "category": "漏件", "status": "hypothesis", "confidence": "medium",
            "location": {"label": "R7-1 / EN", "ref": "R7", "net": "EN",
                         "document_uuid": "doc1", "object_ids": ["e12"]},
        }]}
        commands = locate_commands(report)
        self.assertEqual(len(commands), 1)
        self.assertEqual(commands[0]["ref"], "R7")
        self.assertEqual(commands[0]["objectIds"], ["e12"])

        code = pair("start", {})["code"]
        queued = queue_locate(code, report)
        self.assertEqual(len(queued), 1)
        self.assertEqual(pair("poll", {"code": code})["command"]["net"], "EN")


if __name__ == "__main__":
    unittest.main()
