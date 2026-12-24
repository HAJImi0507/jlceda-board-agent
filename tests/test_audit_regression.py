"""Regression suite for FINAL_AUDIT_FIXLIST.md section 4 (five must-pass groups)."""
import base64
import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from board_agent import eda_pair, eda_parser, report
from board_agent.agent import retry_once, run_agent
from board_agent.eda_bridge import build_ir, locate_commands, pairing_documents
from board_agent.eda_pair import pair, reset
from board_agent.intake import review
from board_agent.providers import ProviderError, ScriptedProvider, build
from board_agent.report import ReportError, validate
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox

ROOT = Path(__file__).resolve().parent.parent
TPS = ROOT / "参考工程/TPS54331-DCDC/ProPrj_TPS54331降压 DCDC 3.3V_2026-12-07.epro"
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"
EXTENSION = ROOT / "eda_extension/dist/index.js"


def row(kind, value, oid="1", ticket=None):
    header = {"type": kind, "id": oid}
    if ticket is not None:
        header["ticket"] = ticket
    body = json.dumps(value) if value is not None else ""
    return json.dumps(header) + "||" + body + "|\n"


def b64(path):
    return base64.b64encode(Path(path).read_bytes()).decode()


class Group1MultiRoundSession(unittest.TestCase):
    """Case B multi-round closure: round 2 uploads nothing and still sees round 1."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = SessionStore(Path(self.dir.name))

    def tearDown(self):
        self.dir.cleanup()

    def _files(self):
        return [{"name": "board.epro", "data": b64(STM)},
                {"name": "tx.csv", "data": b64(ROOT / "examples/B/tx.csv")}]

    def test_second_round_without_uploads_keeps_first_round_evidence(self):
        first = review({"description": "发送固定 0x55，接收端乱码。", "files": self._files(),
                        "mode": "offline"}, session_store=self.store)
        self.assertEqual(first["round"], 1)
        names = {e["name"] for e in first["evidence"]}
        self.assertIn("board.epro", names)
        self.assertIn("tx.csv", names)

        second = review({"description": "接收端波特率是 115200。", "files": [],
                         "mode": "offline", "session_id": first["session_id"]},
                        session_store=self.store)
        self.assertEqual(second["round"], 2)
        second_names = {e["name"] for e in second["evidence"]}
        self.assertIn("board.epro", second_names)
        self.assertIn("tx.csv", second_names)
        self.assertTrue(any("115200" in h["observation"] or "位宽" in h["observation"]
                            for h in second["report"]["hypotheses"]))
        # The waveform computed in round 2 must be the round-1 capture.
        self.assertTrue(any("104.00" in h["observation"]
                            for h in second["report"]["hypotheses"]))

    def test_retry_after_a_failed_round_still_carries_every_attachment(self):
        bad = json.dumps({"summary": "x", "conclusion_status": "hypothesis",
                          "hypotheses": [], "checks": [], "out_of_scope_notes": [],
                          "model_trace": {}})
        failing = ScriptedProvider([{"text": bad}, {"text": bad}])
        with self.assertRaises(RuntimeError):
            review({"description": "乱码", "files": self._files(), "strict": True},
                   provider=failing, session_store=self.store)
        session = next(iter(self.store.root.iterdir()))
        retried = review({"description": "重试", "files": self._files(),
                          "mode": "offline",
                          "session_id": session.name}, session_store=self.store)
        names = {e["name"] for e in retried["evidence"]}
        self.assertIn("board.epro", names)
        self.assertIn("tx.csv", names)

    def test_history_is_restorable_from_the_session_endpoint_state(self):
        first = review({"description": "乱码", "files": self._files(), "mode": "offline"},
                       session_store=self.store)
        state = self.store.load(first["session_id"]).state
        self.assertEqual(len(state["rounds"]), 1)
        self.assertTrue(state["rounds"][0]["report"])
        self.assertEqual(len(state["rounds"][0]["attachments"]), 2)
        self.assertIn("design_index", state)


class Group2RoiVisualClosure(unittest.TestCase):
    """An ROI created by a tool reaches the next round as pixels and can be cited."""

    def _box(self):
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "焊点可疑"})
        buffer = io.BytesIO()
        Image.new("RGB", (2400, 1800), "white").save(buffer, "JPEG")
        store.add({"id": "E1", "name": "board.jpg", "kind": "image",
                   "raw": buffer.getvalue()})
        return ToolBox(store=store), store

    def test_roi_image_is_sent_to_the_next_round_and_can_be_cited(self):
        box, store = self._box()
        report = {
            "summary": "U3 引脚区域焊点可疑。", "conclusion_status": "hypothesis",
            "hypotheses": [{
                "category": "虚焊", "status": "hypothesis", "confidence": "low",
                "location": {"label": "U3 引脚区域"},
                "observation": "局部放大后可见焊盘润湿不足。",
                "evidence": ["E1-ROI-1"], "counter_evidence": "仅为照片疑点。",
                "repair": "补焊后复测。", "revision": "优化钢网开口。",
                "verify": "补焊前后对照通断与波形。",
            }],
            "checks": [{"id": "c1", "instruction": "补焊后复测通断。",
                        "expected_if_true": "通断恢复。", "expected_if_false": "仍开路。",
                        "evidence": ["E1-ROI-1"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        provider = ScriptedProvider([
            {"tool_calls": [{"id": "c1", "name": "inspect_image_roi",
                             "arguments": {"evidence_id": "E1", "x1": 0.1, "y1": 0.1,
                                           "x2": 0.4, "y2": 0.4,
                                           "reason": "检查 U3 引脚焊点"}}]},
            {"text": json.dumps(report, ensure_ascii=False)},
        ])
        outcome = run_agent(provider, box, "焊点可疑")
        self.assertEqual(outcome["report"]["hypotheses"][0]["evidence"], ["E1-ROI-1"])

        # The second provider call must carry the ROI pixels.
        second_messages = provider.calls[1]["messages"]
        roi_messages = [m for m in second_messages
                        if m.get("images") and "E1-ROI-1" in m.get("text", "")]
        self.assertTrue(roi_messages)
        self.assertTrue(roi_messages[0]["images"][0])

        # And the ROI must appear in the exported evidence index.
        cards = store.cards()
        self.assertIn("E1-ROI-1", {c["id"] for c in cards})

    def test_citing_an_unknown_roi_is_still_rejected(self):
        box, _ = self._box()
        report = {
            "summary": "x", "conclusion_status": "hypothesis",
            "hypotheses": [{"category": "虚焊", "status": "hypothesis",
                            "confidence": "low", "location": {"label": "x"},
                            "observation": "x", "evidence": ["E1-ROI-9"],
                            "counter_evidence": "无", "repair": "x", "revision": "x",
                            "verify": "x"}],
            "checks": [{"id": "c", "instruction": "x", "expected_if_true": "x",
                        "expected_if_false": "x", "evidence": ["E0"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        provider = ScriptedProvider([{"text": json.dumps(report, ensure_ascii=False)}])
        with self.assertRaises(Exception):
            run_agent(provider, box, "x")


class Group3CrossBoardAndAntiForgery(unittest.TestCase):
    def test_two_boards_from_different_uploads_raise_the_warning(self):
        ir = eda_parser.parse_files([("a.epro", TPS.read_bytes()),
                                     ("b.epro", STM.read_bytes())])
        self.assertTrue(ir.cross_board())
        self.assertTrue(any("CROSS_BOARD_WARNING" in w for w in ir.warnings))

    def test_anonymous_pages_from_two_sources_are_not_paired(self):
        sch = (row("DOCHEAD", {"docType": "SCH_PAGE", "uuid": "s1"})
               + row("COMPONENT", {"x": 0, "y": 0, "attrs": {"Designator": "R7"}}, "c1"))
        pcb = (row("DOCHEAD", {"docType": "PCB", "uuid": "p1", "unit": "mil"})
               + row("COMPONENT", {"x": 0, "y": 0, "attrs": {"Designator": "R7"}}, "c2")
               + row("PAD_NET", {"padNet": "EN", "padId": "p1"},
                     json.dumps([0, "c2", "1"])))
        ir = eda_parser.parse_files([("sch.esch2", sch.encode()),
                                     ("pcb.epcb2", pcb.encode())])
        self.assertTrue(ir.cross_board())
        self.assertTrue(any("CROSS_BOARD_WARNING" in w for w in ir.warnings))

    def test_plugin_documents_with_different_boards_are_refused_at_send(self):
        reset()
        code = pair("start", {})["code"]
        source = row("DOCHEAD", {"docType": "PCB", "uuid": "d1", "unit": "mil"})
        pair("send", {"code": code, "source": source, "type": 3, "uuid": "d1",
                      "projectUuid": "p1", "boardName": "BoardA"})
        with self.assertRaises(ValueError):
            pair("send", {"code": code, "source": source, "type": 3, "uuid": "d2",
                          "projectUuid": "p1", "boardName": "BoardB"})

    def test_plugin_documents_from_two_boards_build_a_cross_board_ir(self):
        reset()
        pcb = (row("DOCHEAD", {"docType": "PCB", "uuid": "d1", "unit": "mil"})
               + row("COMPONENT", {"x": 0, "y": 0, "attrs": {"Designator": "R7"}}, "c1"))
        documents = [
            ("EDA-d1.epcb2", pcb.encode(),
             {"projectUuid": "p1", "projectName": "P", "boardName": "A",
              "documentUuid": "d1", "title": "PCB A"}, "i1"),
            ("EDA-d2.epcb2", pcb.encode(),
             {"projectUuid": "p2", "projectName": "Q", "boardName": "B",
              "documentUuid": "d2", "title": "PCB B"}, "i2"),
        ]
        ir = build_ir(documents)
        self.assertEqual(ir.board_names(), ["A", "B"])
        self.assertTrue(ir.cross_board())
        self.assertTrue(any("CROSS_BOARD_WARNING" in w for w in ir.warnings))

    def test_location_mixing_two_boards_is_rejected(self):
        ir = eda_parser.parse_files([("a.epro", TPS.read_bytes()),
                                     ("b.epro", STM.read_bytes())])
        report = {
            "summary": "x", "conclusion_status": "hypothesis",
            "hypotheses": [{
                "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                "location": {"label": "U3-2 / PA9_TX", "ref": "U3", "pin": "2",
                             "net": "PA9_TX"},
                "observation": "x", "evidence": ["E1"], "counter_evidence": "无",
                "repair": "x", "revision": "x", "verify": "x"}],
            "checks": [{"id": "c", "instruction": "x", "expected_if_true": "x",
                        "expected_if_false": "x", "evidence": ["E1"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        with self.assertRaises(ReportError):
            validate(report, {"E0", "E1"}, ir)

    def test_confirmed_on_a_static_design_file_is_downgraded_everywhere(self):
        report = {
            "summary": "x", "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "漏件", "status": "confirmed", "confidence": "high",
                "location": {"label": "R7"}, "observation": "x", "evidence": ["E1"],
                "counter_evidence": "无", "repair": "x", "revision": "x", "verify": "x"}],
            "checks": [{"id": "c", "instruction": "x", "expected_if_true": "x",
                        "expected_if_false": "x", "evidence": ["E1"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        cleaned, warnings = validate(report, {"E0", "E1"}, None, {"E1": "design"})
        self.assertEqual(cleaned["hypotheses"][0]["status"], "hypothesis")
        self.assertEqual(cleaned["conclusion_status"], "hypothesis")
        self.assertTrue(any("实测" in w for w in warnings))

    def test_confirmed_with_a_measured_capture_survives(self):
        report = {
            "summary": "x", "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "引脚配置", "status": "confirmed", "confidence": "high",
                "location": {"label": "TX"}, "observation": "x", "evidence": ["E2"],
                "counter_evidence": "无", "repair": "x", "revision": "x", "verify": "x"}],
            "checks": [{"id": "c", "instruction": "x", "expected_if_true": "x",
                        "expected_if_false": "x", "evidence": ["E2"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        cleaned, _ = validate(report, {"E0", "E2"}, None, {"E2": "csv"})
        self.assertEqual(cleaned["hypotheses"][0]["status"], "confirmed")
        self.assertEqual(cleaned["conclusion_status"], "confirmed")


class Group4ReplayAndPlugin(unittest.TestCase):
    def test_same_uuid_double_dochead_deletes_across_blocks(self):
        line = dict(netName="EN", startX=0, startY=0, endX=3, endY=4, width=5, layerId=1)
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "u", "unit": "mil"})
               + row("LINE", line, "old")
               + row("DOCHEAD", {"docType": "PCB", "uuid": "u", "unit": "mil"})
               + row("LINE", None, "old")            # deleted in the later block
               + row("LINE", line, "new")).encode()
        doc = eda_parser.parse_document("board.epcb2", raw).documents[0]
        self.assertEqual([t.id for t in doc.traces], ["new"])

    def test_null_ticket_does_not_break_replay(self):
        line = dict(netName="EN", startX=0, startY=0, endX=3, endY=4, width=5, layerId=1)
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "u", "unit": "mil"})
               + '{"type":"LINE","id":"a","ticket":null}||'
               + json.dumps(line) + "|\n").encode()
        doc = eda_parser.parse_document("board.epcb2", raw).documents[0]
        self.assertEqual(len(doc.traces), 1)

    def test_pad_net_before_component_is_still_attached(self):
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "u", "unit": "mil"})
               + row("PAD_NET", {"padNet": "EN", "padId": "p1"},
                     json.dumps([0, "c1", "1"]))
               + row("COMPONENT", {"x": 0, "y": 0, "attrs": {"Designator": "R7"}}, "c1")
               ).encode()
        doc = eda_parser.parse_document("board.epcb2", raw).documents[0]
        self.assertEqual(doc.components["c1"].pads["1"]["net"], "EN")

    def test_rotation_then_mirror_composite_transform(self):
        # rotate 90° clockwise first, then mirror horizontally
        self.assertEqual(eda_parser.transform(0, 10, 100, 100, 90, True), (110, 100))
        # the old "mirror first" order would have produced (90, 100)
        self.assertNotEqual(eda_parser.transform(0, 10, 100, 100, 90, True), (90, 100))

    def test_position_x_y_is_accepted(self):
        raw = (row("DOCHEAD", {"docType": "PCB", "uuid": "u", "unit": "mil"})
               + row("COMPONENT", {"positionX": 5, "positionY": 7,
                                   "attrs": {"Designator": "R1"}}, "c1")).encode()
        doc = eda_parser.parse_document("board.epcb2", raw).documents[0]
        self.assertEqual((doc.components["c1"].x, doc.components["c1"].y), (5, 7))

    def test_normal_two_domain_part_is_not_ambiguous(self):
        ir = eda_parser.parse_path(STM)
        box = ToolBox(ir=ir, store=EvidenceStore())
        result = box.query_components(designator="H4")
        self.assertTrue(result["matches"])
        self.assertFalse(any(m["ambiguous"] for m in result["matches"]))

    def test_real_duplicate_designator_stays_ambiguous(self):
        ir = eda_parser.parse_path(TPS)
        box = ToolBox(ir=ir, store=EvidenceStore())
        result = box.query_components(designator="-")
        self.assertTrue(all(m["ambiguous"] for m in result["matches"]))

    def test_pairing_documents_drains_two_pages_without_looping(self):
        reset()
        code = pair("start", {})["code"]
        source = row("DOCHEAD", {"docType": "PCB", "uuid": "d", "unit": "mil"})
        pair("send", {"code": code, "source": source, "type": 3, "uuid": "d1"})
        pair("send", {"code": code, "source": source, "type": 3, "uuid": "d2"})
        documents = pairing_documents(code)
        self.assertEqual(len(documents), 2)
        self.assertTrue(pair("receive", {"code": code})["pending"])

    def test_locate_command_carries_the_document_type(self):
        ir = eda_parser.parse_path(STM)
        pcb = [d for d in ir.documents if d.domain == "PCB"][0]
        report = {"hypotheses": [{
            "category": "漏件", "status": "hypothesis", "confidence": "medium",
            "location": {"label": "H4", "ref": "H4",
                         "document_uuid": pcb.uuid},
        }]}
        commands = locate_commands(report, ir)
        self.assertEqual(commands[0]["documentType"], 3)

    def test_backend_completes_a_locate_command_from_the_session_index(self):
        from board_agent.web import resolve_locate
        with tempfile.TemporaryDirectory() as folder:
            store = SessionStore(Path(folder))
            session = store.create()
            session.state["design_index"] = {
                "documents": [{"uuid": "pcb-1", "domain": "PCB", "board": "Board1"},
                              {"uuid": "sch-1", "domain": "SCH_PAGE", "board": "Board1"}],
                "refs": {"H4": ["pcb-1"]},
            }
            session.save()
            data = resolve_locate({"session_id": session.id, "ref": "H4", "net": "PA9_TX"},
                                 store=store)
        self.assertEqual(data["documentUuid"], "pcb-1")
        self.assertEqual(data["documentType"], 3)

    def test_backend_never_guesses_a_document_type_without_an_index(self):
        from board_agent.web import resolve_locate
        data = resolve_locate({"ref": "H4"})
        self.assertEqual(data["documentType"], 1)

    def test_extension_awaits_every_async_select_api(self):
        source = EXTENSION.read_text(encoding="utf-8")
        self.assertIn("await control.clearSelected()", source)
        self.assertIn("await control.doCrossProbeSelect(", source)
        self.assertIn("await control.doSelectPrimitives(", source)

    def test_pcb_inference_never_erases_unresolved_pins(self):
        ir = eda_parser.parse_path(STM)
        sch = [d for d in ir.documents if d.domain == "SCH_PAGE"][0]
        inferred = sum(len(c.pcb_inferred_pins) for c in sch.components.values())
        unresolved = sum(len(c.unresolved_pins) for c in sch.components.values())
        self.assertGreater(inferred, 0)
        self.assertGreater(unresolved, 0)


class Group5Security(unittest.TestCase):
    def test_request_supplied_executable_is_ignored(self):
        import os
        old = os.environ.get("BOARD_AGENT_DSH")
        try:
            with tempfile.TemporaryDirectory() as folder:
                fake_dsh = Path(folder) / "fake_dsh.cmd"
                fake_dsh.write_text("@echo off\n", encoding="utf-8")
                os.environ["BOARD_AGENT_DSH"] = str(fake_dsh)
                provider = build("dsh", {"executable": "C:/Windows/System32/calc.exe"})
                self.assertEqual(Path(provider.executable), fake_dsh)
                self.assertNotIn("calc.exe", str(provider.executable))
        finally:
            if old is None:
                os.environ.pop("BOARD_AGENT_DSH", None)
            else:
                os.environ["BOARD_AGENT_DSH"] = old

    def test_unknown_mode_is_rejected(self):
        with self.assertRaises(ProviderError):
            build("shell", {})

    def test_custom_base_never_receives_the_server_key(self):
        import os
        os.environ["BOARD_AGENT_API_KEY"] = "SERVER-SECRET-KEY"
        os.environ["BOARD_AGENT_API_BASE"] = "https://server.example/v1"
        try:
            provider = build("openai_compat", {"base": "https://attacker.example/v1"})
            self.assertEqual(provider.key, "")
            same = build("openai_compat", {"base": "https://server.example/v1"})
            self.assertEqual(same.key, "SERVER-SECRET-KEY")
        finally:
            os.environ.pop("BOARD_AGENT_API_KEY", None)
            os.environ.pop("BOARD_AGENT_API_BASE", None)

    def test_gemini_key_travels_in_a_header_not_the_url(self):
        from board_agent import providers
        captured = {}

        def fake_post(url, payload, headers, timeout=170, secrets=()):
            captured["url"] = url
            captured["headers"] = headers
            return {"candidates": [{"content": {"parts": [{"text": "OK"}]}}]}

        original = providers._post_json
        providers._post_json = fake_post
        try:
            provider = build("gemini", {"key": "SECRET-GEMINI-KEY"})
            provider.complete("s", [{"role": "user", "text": "hi"}], [])
        finally:
            providers._post_json = original
        self.assertNotIn("SECRET-GEMINI-KEY", captured["url"])
        self.assertEqual(captured["headers"]["x-goog-api-key"], "SECRET-GEMINI-KEY")

    def test_secrets_are_redacted_from_error_messages(self):
        from board_agent import providers
        import urllib.error
        from unittest.mock import patch

        secret = "SECRET-BOUNDARY-KEY-98765"
        body = ("x" * 392 + secret + "tail").encode("utf-8")

        def fake_urlopen(req, timeout=170):
            raise urllib.error.HTTPError(
                req.full_url, 401, "Unauthorized", {}, io.BytesIO(body))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            provider = build("openai_compat", {"base": "https://x/v1", "key": secret})
            with self.assertRaises(ProviderError) as caught:
                provider.complete("s", [{"role": "user", "text": "hi"}], [])
        msg = str(caught.exception)
        self.assertNotIn("SECRET-BOUNDARY", msg)
        self.assertIn("***", msg)


class Group6FinalSignoff(unittest.TestCase):
    def _base_report(self, status="confirmed", evidence=None, location=None):
        return {
            "summary": "测试结论",
            "conclusion_status": status,
            "hypotheses": [{
                "category": "设计缺陷", "status": status, "confidence": "high",
                "location": location or {"label": "U3-2 / VIN", "ref": "U3", "pin": "2", "net": "VIN"},
                "observation": "观察内容",
                "evidence": evidence or ["E1"],
                "counter_evidence": "无",
                "repair": "先测电压再操作",
                "revision": "下版调整",
                "verify": "复测确认",
            }],
            "checks": [{
                "id": "c1", "instruction": "实测引脚",
                "expected_if_true": "电压正常", "expected_if_false": "电压异常",
                "evidence": evidence or ["E1"],
            }],
            "out_of_scope_notes": [],
            "model_trace": {"provider": "test", "model": "test", "mode": "agent_loop", "tool_calls": []},
        }

    def test_static_pdf_image_firmware_cannot_confirm(self):
        ir = eda_parser.parse_path(TPS)
        for kind in ("pdf", "image", "firmware", "design"):
            cleaned, warns = report.validate(
                self._base_report(status="confirmed", evidence=["E1"]),
                {"E0", "E1"}, ir, {"E0": "text", "E1": kind},
            )
            self.assertEqual(cleaned["hypotheses"][0]["status"], "hypothesis", kind)
            self.assertEqual(cleaned["conclusion_status"], "hypothesis", kind)
            self.assertTrue(warns)

    def test_same_pcb_mismatched_ref_and_object_id_rejected(self):
        ir = eda_parser.parse_path(TPS)
        bad_loc = {"label": "U3-2 / VIN", "ref": "U3", "pin": "2", "net": "VIN", "object_ids": ["e200"]}
        with self.assertRaises(ReportError):
            report.validate(
                self._base_report(status="hypothesis", evidence=["E1"], location=bad_loc),
                {"E0", "E1"}, ir, {"E0": "text", "E1": "csv"},
            )

    def test_tps54331_second_pcb_with_leading_footprint_is_parsed(self):
        ir = eda_parser.parse_path(TPS)
        pcb_boards = [(d.identity or {}).get("board_name") for d in ir.documents if d.domain == "PCB"]
        self.assertIn("2.0", pcb_boards)
        self.assertIn("TPS5433 降压 错误", pcb_boards)

    def test_pcb_inferred_pins_stay_out_of_schematic_pins(self):
        ir = eda_parser.parse_path(STM)
        sch = [d for d in ir.documents if d.domain == "SCH_PAGE"][0]
        for comp in sch.components.values():
            for pin in comp.pcb_inferred_pins:
                self.assertNotIn(pin, comp.pins)

    def test_two_round_roi_crops_do_not_overwrite_and_session_persists_markdown(self):
        img = Image.new("RGB", (400, 400), "white")
        img.paste(Image.new("RGB", (200, 400), "red"), (0, 0))
        img.paste(Image.new("RGB", (200, 400), "blue"), (200, 0))
        buf = io.BytesIO()
        img.save(buf, "JPEG")
        raw = buf.getvalue()
        with tempfile.TemporaryDirectory() as folder:
            ws = Path(folder)
            s1, s2 = EvidenceStore(), EvidenceStore()
            s1.add({"id": "E1", "name": "b.jpg", "kind": "image", "raw": raw})
            s2.add({"id": "E1", "name": "b.jpg", "kind": "image", "raw": raw})
            p1 = Path(ToolBox(store=s1, workspace=ws).inspect_image_roi("E1", 0.0, 0.0, 0.4, 0.4, "r1") and s1.get("E1-ROI-1")["path"])
            p2 = Path(ToolBox(store=s2, workspace=ws).inspect_image_roi("E1", 0.5, 0.5, 0.9, 0.9, "r2") and s2.get("E1-ROI-1")["path"])
            self.assertTrue(p1.is_file() and p2.is_file())
            self.assertNotEqual(p1, p2)

    def test_held_session_lock_is_never_evicted(self):
        from board_agent import web
        sid = "lock-test-session-01"
        lock = web.session_lock(sid)
        self.assertTrue(lock.acquire(blocking=False))
        try:
            # Force timestamp far into the past while still held.
            web._session_locks[sid] = (lock, 0.0)
            same = web.session_lock(sid)
            self.assertIs(same, lock)
            self.assertFalse(same.acquire(blocking=False))
        finally:
            web.release_session_lock(sid, lock)

    def test_multi_tool_roi_and_budget_order(self):
        buf = io.BytesIO()
        Image.new("RGB", (200, 200), "white").save(buf, "PNG")
        store = EvidenceStore()
        store.add({"id": "E0", "name": "描述", "kind": "text", "detail": "d"})
        store.add({"id": "E1", "name": "b.png", "kind": "image", "raw": buf.getvalue()})
        ir = eda_parser.parse_path(STM)
        toolbox = ToolBox(ir=ir, store=store)
        final = self._base_report(
            status="hypothesis", evidence=["E1-ROI-1"],
            location={"label": "H4-15", "ref": "H4", "pin": "15", "net": "PA9_TX"},
        )
        turns = [
            {"text": "", "tool_calls": [
                {"id": "c_roi", "name": "inspect_image_roi",
                 "arguments": {"evidence_id": "E1", "x1": 0.1, "y1": 0.1, "x2": 0.5, "y2": 0.5, "reason": "check"}},
                {"id": "c_q", "name": "query_components", "arguments": {"designator": "H4"}},
            ]},
            {"text": json.dumps(final, ensure_ascii=False), "tool_calls": []},
        ]
        prov = ScriptedProvider(turns)
        outcome = retry_once(prov, toolbox, "check H4", ir=ir)
        self.assertEqual(outcome["report"]["hypotheses"][0]["evidence"], ["E1-ROI-1"])
        # Verify the second turn saw both tool replies BEFORE the ROI user image.
        second_msgs = prov.calls[1]["messages"]
        roles = [m["role"] for m in second_msgs]
        idx_assistant = roles.index("assistant")
        self.assertEqual(roles[idx_assistant + 1:idx_assistant + 4], ["tool", "tool", "user"])

    def test_resolve_locate_supports_net_only_and_populates_objects(self):
        from board_agent.web import resolve_locate
        with tempfile.TemporaryDirectory() as folder:
            store = SessionStore(Path(folder))
            res = review(
                {"description": "check STM32", "mode": "offline",
                 "files": [{"name": STM.name, "data": base64.b64encode(STM.read_bytes()).decode()}]},
                session_store=store,
            )
            by_net = resolve_locate({"session_id": res["session_id"], "net": "PA9_TX"}, store=store)
            self.assertTrue(by_net["documentUuid"])
            self.assertEqual(by_net["documentType"], 3)
            by_ref = resolve_locate({"session_id": res["session_id"], "ref": "H4"}, store=store)
            self.assertTrue(by_ref["objectIds"])

    def test_receive_returns_batch_done_atomically(self):
        eda_pair.reset()
        code = eda_pair.pair("start", {})["code"]
        eda_pair.pair("batch", {"code": code})
        res = eda_pair.pair("receive", {"code": code})
        self.assertTrue(res["pending"])
        self.assertTrue(res["batch_done"])

    def test_short_pre_frame_idle_is_not_confirmed_uart_frame(self):
        from board_agent.evidence import capture
        # Falling edge right at t=5us (< 0.85 * 104us) followed by 0x55 edges.
        rows = ["time_us,tx", "0,1", "5,0"]
        t = 5
        for i in range(1, 10):
            t += 104
            rows.append(f"{t},{i % 2}")
        rows.append(f"{t + 200},1")
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder) / "short.csv"
            p.write_text("\n".join(rows) + "\n", encoding="utf-8")
            meta = capture(Path(folder), {"file": "short.csv", "time": "time_us", "channel": "tx",
                                          "time_unit": "us", "unit": "logic", "window": [0, t + 200]})
        self.assertNotIn("frame", meta)
        self.assertIn("baud_estimate", meta)

    def test_diagnose_ripple_accepts_ns_time_unit(self):
        from board_agent.diagnose import assess
        setup = {"load_mA": 100, "input_V": 12, "probe": "10x", "bandwidth_MHz": 20,
                 "coupling": "AC", "sample_rate_Hz": 1e9}
        meas = {
            "baseline": {"vpp_mV": 20.0, "window": [0, 20000], "time_unit": "ns"},
            "suspect": {"vpp_mV": 80.0, "window": [0, 20000], "time_unit": "ns"},
        }
        facts, _ = assess({"kind": "ripple"}, meas, {"setups": {"baseline": setup, "suspect": setup}})
        self.assertTrue(any("+60.00 mV" in f["text"] for f in facts))

    def test_stm32_boot0_counts_two_real_layer_transitions(self):
        ir = eda_parser.parse_path(STM)
        pcb = [d for d in ir.documents if d.domain == "PCB"][0]
        topo = eda_parser.net_topology(pcb, "BOOT0")
        self.assertEqual(topo["layer_transitions"], 2)


if __name__ == "__main__":
    unittest.main()
