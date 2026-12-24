import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from board_agent import eda_pair, eda_parser, providers
from board_agent.__main__ import diagnose
from board_agent.agent import run_agent
from board_agent.evidence import capture
from board_agent.intake import _parse_pages, wave
from board_agent.offline import offline_report
from board_agent.providers import GeminiProvider, ProviderError, ScriptedProvider
from board_agent.report import ReportError, validate
from board_agent.tools import EvidenceStore, ToolBox, ToolError

ROOT = Path(__file__).resolve().parent.parent
TPS = ROOT / "参考工程/TPS54331-DCDC/ProPrj_TPS54331降压 DCDC 3.3V_2026-12-07.epro"
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"


def v3_row(typ, body, oid="", ticket=1, client=None):
    hdr = {"type": typ, "id": oid, "ticket": ticket}
    if client is not None:
        hdr["client"] = client
    return (json.dumps(hdr, ensure_ascii=False) + "||"
            + ("" if body is None else json.dumps(body, ensure_ascii=False)) + "|\n").encode("utf-8")


class P0SecurityAndReliabilityTests(unittest.TestCase):
    def test_p0_1_missing_units_csv_cannot_confirm_conclusion(self):
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "没输出"})
        store.add({"id": "E1", "name": "bad.csv", "kind": "csv",
                   "raw": b"time,CH1\n0,1\n1,2\n2,3\n"})
        box = ToolBox(ir=None, store=store)
        fake_report = {
            "summary": "已确认 R999 漏件。",
            "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "漏件", "status": "confirmed", "confidence": "high",
                "location": {"label": "R999"}, "observation": "缺单位波形",
                "evidence": ["E1"], "counter_evidence": "无",
                "repair": "x", "revision": "x", "verify": "x",
            }],
            "checks": [{"id": "c1", "instruction": "补测", "expected_if_true": "a",
                        "expected_if_false": "b", "evidence": ["E1"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        provider = ScriptedProvider([{"text": json.dumps(fake_report, ensure_ascii=False)}])
        out = run_agent(provider, box, "没输出")
        self.assertEqual(out["report"]["conclusion_status"], "hypothesis")
        self.assertEqual(out["report"]["hypotheses"][0]["status"], "hypothesis")
        self.assertTrue(out["report"]["summary"].startswith("【待验证】"))

    def test_p0_2_location_validation_blocks_fake_uuid_and_unrelated_object(self):
        ir = eda_parser.parse_path(STM)
        base = {
            "summary": "x", "conclusion_status": "hypothesis",
            "hypotheses": [{
                "category": "设计缺陷", "status": "hypothesis", "confidence": "low",
                "location": {"label": "x", "document_uuid": "NONEXISTENT_UUID_999"},
                "observation": "x", "evidence": ["E0"], "counter_evidence": "无",
                "repair": "x", "revision": "x", "verify": "x",
            }],
            "checks": [{"id": "c1", "instruction": "x", "expected_if_true": "a",
                        "expected_if_false": "b", "evidence": ["E0"]}],
            "out_of_scope_notes": [], "model_trace": {},
        }
        with self.assertRaises(ReportError):
            validate(base, {"E0"}, ir)

        # Find a component NOT on PA9_TX and verify net + unrelated component object_id is rejected
        unrelated = next(c for c in ir.components()
                         if c.domain == "PCB"
                         and "PA9_TX" not in {p.get("net") for p in c.pads.values()})
        base["hypotheses"][0]["location"] = {
            "label": "x", "net": "PA9_TX", "object_ids": [unrelated.id],
        }
        with self.assertRaises(ReportError):
            validate(base, {"E0"}, ir)

    def test_p0_3_waveform_unit_conflicts_and_ch1_missing_units(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            (p / "ch1.csv").write_text("time_us,CH1\n0,1\n10,2\n20,3\n", encoding="utf-8")
            store = EvidenceStore()
            store.add({"id": "E1", "name": "ch1.csv", "kind": "csv",
                       "raw": (p / "ch1.csv").read_bytes(), "path": str(p / "ch1.csv")})
            box = ToolBox(store=store)
            res = box.analyze_waveform("E1")
            self.assertIn("missing_units", res)
            self.assertNotIn("E1", box.verified_evidence)

            # wave() also omits numeric stats when units missing
            w = wave((p / "ch1.csv").read_bytes())
            self.assertTrue(w["missing_units"])
            self.assertNotIn("min", w["channels"][0])

            # Header vs declared unit conflict must raise
            (p / "mv.csv").write_text("time_us,out_mV\n0,10\n10,20\n20,15\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                capture(p, {"file": "mv.csv", "time": "time_us", "channel": "out_mV",
                            "time_unit": "ms", "unit": "mV", "window": [0, 20]})
            with self.assertRaises(ValueError):
                capture(p, {"file": "mv.csv", "time": "time_us", "channel": "out_mV",
                            "time_unit": "us", "unit": "V", "window": [0, 20]})

            # Logic channel cannot be forced to dc
            (p / "tx.csv").write_text("time_us,tx\n0,1\n10,0\n20,1\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                capture(p, {"file": "tx.csv", "time": "time_us", "channel": "tx",
                            "time_unit": "us", "unit": "logic", "window": [0, 20]}, task="dc")

    def test_p0_4_cli_retest_invalidates_on_mismatched_capture_sha256(self):
        with tempfile.TemporaryDirectory() as folder:
            retest = Path(folder) / "retest_stale.json"
            retest.write_text(json.dumps({
                "case": "B", "source": "synthetic",
                "notes": {"retest": {
                    "receiver_baud": 9600, "rx_hex": "55 55 55 55",
                    "format": "8N1", "only_receiver_changed": True,
                    "capture_sha256": "0" * 64,
                }},
            }), encoding="utf-8")
            report = diagnose(ROOT / "examples/B/case.json",
                              [ROOT / "examples/B/followup.json", retest], True)
            self.assertNotEqual(report["next"]["id"], "complete")
            self.assertTrue(any("哈希" in msg for msg in report["issues"]))

    def test_p0_5_safe_redirect_blocks_cross_origin_auth_leak(self):
        import urllib.request
        handler = providers._SafeRedirectHandler()
        req = urllib.request.Request(
            "https://api.example.com/v1/chat/completions",
            headers={"Authorization": "Bearer TOPSECRET"},
        )
        with self.assertRaises(ProviderError):
            handler.redirect_request(req, None, 302, "Found", {},
                                     "https://evil.example.org/steal")
        with self.assertRaises(ProviderError):
            handler.redirect_request(req, None, 302, "Found", {},
                                     "http://api.example.com/v1/chat/completions")

    def test_p0_6_gemini_merges_parallel_tools_and_preserves_signature(self):
        captured = {}

        def fake_post(url, payload, headers, timeout=170, secrets=()):
            captured["url"] = url
            captured["payload"] = payload
            return {"candidates": [{"content": {"parts": [{"text": "{}"}]}}]}

        with patch.object(providers, "_post_json", side_effect=fake_post):
            gp = GeminiProvider(key="K-TEST")
            self.assertEqual(gp.model, "gemini-2.5-flash")
            gp.complete("sys", [
                {"role": "user", "text": "hello"},
                {"role": "assistant", "text": "", "tool_calls": [
                    {"id": "c1", "name": "query_components", "arguments": {"designator": "U1"},
                     "thoughtSignature": "sig-abc"},
                    {"id": "c2", "name": "check_design_consistency", "arguments": {}},
                ]},
                {"role": "tool", "tool_call_id": "c1", "name": "query_components", "text": "{}"},
                {"role": "tool", "tool_call_id": "c2", "name": "check_design_consistency", "text": "{}"},
                {"role": "user", "text": "ROI img", "images": ["AAAA"]},
            ], [])
        contents = captured["payload"]["contents"]
        # Turn 0: user, Turn 1: model (2 calls + sig), Turn 2: single merged user (2 functionResponse + ROI)
        self.assertEqual([c["role"] for c in contents], ["user", "model", "user"])
        self.assertEqual(contents[1]["parts"][0].get("thoughtSignature"), "sig-abc")
        fr_parts = [p for p in contents[2]["parts"] if "functionResponse" in p]
        self.assertEqual(len(fr_parts), 2)

    def test_p0_7_v3_variants_and_parse_files_footprint_attachment(self):
        fp_raw = (
            v3_row("DOCHEAD", {"docType": "FOOTPRINT", "uuid": "fp1"})
            + v3_row("PAD", {"num": "1", "centerX": 10, "centerY": 0}, "p1")
            + v3_row("PAD", {"num": "2", "centerX": 20, "centerY": 0}, "p2")
        )
        pcb_raw = (
            v3_row("DOCHEAD", {"docType": "PCB", "uuid": "pcb1", "unit": "mm"})
            + v3_row("COMPONENT", {"x": 100, "y": 50, "angle": 0,
                                   "attrs": {"Designator": "U1", "Footprint": "fp1"}}, "c1")
            + v3_row("PAD_NET", {"padNum": "1", "padId": "p1", "padNet": "3V3"}, "c1", ticket=1)
            + v3_row("PAD_NET", {"padNum": "2", "padId": "p2", "padNet": "GND"}, "c1", ticket=1)
            + v3_row("VIA", {"netName": "3V3", "centerX": 110, "centerY": 50, "viaDiameter": 0.6}, "v1")
        )
        # PCB uploaded BEFORE footprint still gets pad coordinates attached!
        ir = eda_parser.parse_files([("board.epcb2", pcb_raw), ("lib.efoo", fp_raw)])
        u1 = ir.find("U1")[0]
        self.assertEqual(set(u1.pads.keys()), {"1", "2"})
        self.assertEqual(u1.pads["1"]["xy"], [110.0, 50.0])
        self.assertEqual(ir.documents[0].vias[0].diameter, 0.6)

        # V3 WIRE.dots + client tie-breaker (smaller client wins on equal ticket)
        sch_raw = (
            v3_row("DOCHEAD", {"docType": "SCH_PAGE", "uuid": "s1"})
            + v3_row("WIRE", {"dots": [0, 0, 10, 0], "net": "WIN_NET"}, "w1", ticket=5, client=1)
            + v3_row("WIRE", {"dots": [0, 0, 10, 0], "net": "LOSE_NET"}, "w1", ticket=5, client=2)
        )
        ir_sch = eda_parser.parse_files([("sheet.esch2", sch_raw)])
        self.assertEqual(ir_sch.documents[0].wires[0]["net"], "WIN_NET")

    def test_p0_8_eda_pair_refreshes_ttl_and_parse_pages_rejects_zero(self):
        eda_pair.reset()
        with self.assertRaises(ValueError):
            _parse_pages(0, "test")
        code = eda_pair.pair("start", {})["code"]
        doc_src = '{"type":"DOCHEAD"}\n{"docType":"PCB","uuid":"u1"}\n'
        eda_pair.pair("send", {"code": code, "type": 3, "uuid": "u1",
                               "projectUuid": "p1", "boardName": "B1", "source": doc_src})
        with patch("board_agent.eda_pair.time.monotonic", return_value=eda_pair._sessions[code]["created"] + 150):
            eda_pair.pair("poll", {"code": code})
        with patch("board_agent.eda_pair.time.monotonic", return_value=eda_pair._sessions[code]["created"] + 250):
            res = eda_pair.pair("poll", {"code": code})
            self.assertTrue(res["pending"])


class ThreeBoardClassDiagnosisTests(unittest.TestCase):
    def test_shoddy_board_mm_decoupling_missing_far_and_narrow_power_trace(self):
        # 烂板: mm units, U1 3V3 has NO decoupling cap, U2 5V has cap 20mm away (>10.16mm),
        # and 3V3 power trace is only 0.15mm wide (<0.30mm).
        fp_raw = (
            v3_row("DOCHEAD", {"docType": "FOOTPRINT", "uuid": "fp2"})
            + v3_row("PAD", {"num": "1", "centerX": 0, "centerY": 0}, "p1")
            + v3_row("PAD", {"num": "2", "centerX": 2, "centerY": 0}, "p2")
        )
        pcb_raw = (
            v3_row("DOCHEAD", {"docType": "PCB", "uuid": "pcb_shoddy", "unit": "mm"})
            + v3_row("LAYER", {"id": 1, "name": "TopLayer"}, "l1")
            + v3_row("COMPONENT", {"x": 10, "y": 10, "attrs": {"Designator": "U1", "Footprint": "fp2"}}, "u1")
            + v3_row("PAD_NET", {"padNum": "1", "padId": "p1", "padNet": "3V3"}, "u1")
            + v3_row("PAD_NET", {"padNum": "2", "padId": "p2", "padNet": "GND"}, "u1")
            + v3_row("COMPONENT", {"x": 30, "y": 10, "attrs": {"Designator": "U2", "Footprint": "fp2"}}, "u2")
            + v3_row("PAD_NET", {"padNum": "1", "padId": "p1", "padNet": "5V"}, "u2")
            + v3_row("PAD_NET", {"padNum": "2", "padId": "p2", "padNet": "GND"}, "u2")
            + v3_row("COMPONENT", {"x": 50, "y": 10, "attrs": {"Designator": "C1", "Footprint": "fp2"}}, "c1")
            + v3_row("PAD_NET", {"padNum": "1", "padId": "p1", "padNet": "5V"}, "c1")
            + v3_row("PAD_NET", {"padNum": "2", "padId": "p2", "padNet": "GND"}, "c1")
            + v3_row("LINE", {"netName": "3V3", "layerId": 1, "startX": 10, "startY": 10,
                              "endX": 25, "endY": 10, "width": 0.15}, "t1")
        )
        ir = eda_parser.parse_files([("shoddy.epcb2", pcb_raw), ("lib.efoo", fp_raw)])
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": "带载纹波大且容易重启"})
        store.add({"id": "E1", "name": "shoddy.epcb2", "kind": "design", "detail": []})
        box = ToolBox(ir=ir, store=store)
        cons = box.check_design_consistency()["per_board"][0]
        self.assertTrue(cons["decoupling_far"])
        self.assertTrue(cons["decoupling_missing"])
        self.assertTrue(cons["narrow_power_traces"])
        out = offline_report(box, "带载纹波大且容易重启", ir=ir)
        self.assertIn("烂板", out["report"]["summary"])
        self.assertTrue(out["report"]["hypotheses"])

    def test_broken_board_short_circuit_and_photo_triggers_safe_power_off_check(self):
        buf = io.BytesIO()
        Image.new("RGB", (200, 200), "gray").save(buf, "JPEG")
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text",
                   "detail": "上电短路发烫，3V3 对地 0.2Ω，怀疑电容击穿"})
        store.add({"id": "E1", "name": "board.jpg", "kind": "image", "raw": buf.getvalue()})
        box = ToolBox(ir=None, store=store)
        out = offline_report(box, "上电短路发烫，3V3 对地 0.2Ω，怀疑电容击穿")
        self.assertEqual(out["report"]["conclusion_status"], "hypothesis")
        self.assertIn("坏板", out["report"]["summary"])
        self.assertIn("断电", out["report"]["checks"][0]["instruction"])
        self.assertTrue(any("图像" in n for n in out["report"]["out_of_scope_notes"]))

    def test_looks_good_fails_on_powerup_silent_bugs_and_firmware_mismatch(self):
        # 表面完好但上电不工作:
        # 1) unrouted net (I2C_SDA has 2 pads and 0 traces)
        # 2) I2C_SDA has no pull-up resistor to supply rail
        # 3) similar net typo (3V3 vs 3.3V)
        # 4) floating control pin (NRST on single IC)
        # 5) critical DNP resistor on EN
        pcb_raw = (
            v3_row("DOCHEAD", {"docType": "PCB", "uuid": "pcb_silent", "unit": "mm"})
            + v3_row("COMPONENT", {"x": 0, "y": 0, "attrs": {"Designator": "U1"}}, "u1")
            + v3_row("PAD_NET", {"padNum": "1", "padId": "p1", "padNet": "3V3"}, "u1")
            + v3_row("PAD_NET", {"padNum": "2", "padId": "p2", "padNet": "I2C_SDA"}, "u1")
            + v3_row("PAD_NET", {"padNum": "3", "padId": "p3", "padNet": "NRST"}, "u1")
            + v3_row("PAD_NET", {"padNum": "4", "padId": "p4", "padNet": "EN"}, "u1")
            + v3_row("COMPONENT", {"x": 20, "y": 0, "attrs": {"Designator": "U2"}}, "u2")
            + v3_row("PAD_NET", {"padNum": "1", "padId": "p1", "padNet": "3.3V"}, "u2")
            + v3_row("PAD_NET", {"padNum": "2", "padId": "p2", "padNet": "I2C_SDA"}, "u2")
            + v3_row("COMPONENT", {"x": 10, "y": 5, "attrs": {"Designator": "R9", "DNP": "yes"}}, "r9")
            + v3_row("PAD_NET", {"padNum": "1", "padId": "p1", "padNet": "EN"}, "r9")
            + v3_row("PAD_NET", {"padNum": "2", "padId": "p2", "padNet": "3V3"}, "r9")
        )
        ir = eda_parser.parse_files([("silent.epcb2", pcb_raw)])
        store = EvidenceStore()
        store.add({"id": "E0", "name": "用户描述", "kind": "text",
                   "detail": "板子外观完好电源灯亮，但上电不工作无响应"})
        store.add({"id": "E1", "name": "silent.epcb2", "kind": "design", "detail": []})
        # Also attach a 9600-baud UART waveform + 115200-baud firmware .ioc!
        rows = ["time_us,tx"]
        t = 0.0
        for level in (1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1, 1):
            for _ in range(10):
                rows.append(f"{t:.1f},{level}")
                t += 10.4
        with tempfile.TemporaryDirectory() as folder:
            csv_path = Path(folder) / "tx.csv"
            csv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
            store.add({"id": "E2", "name": "tx.csv", "kind": "csv",
                       "raw": csv_path.read_bytes(), "path": str(csv_path)})
            store.add({"id": "E3", "name": "app.ioc", "kind": "firmware",
                       "raw": b"USART1.BaudRate=115200\nRCC.SYSCLKFreq_VALUE=72000000\n"})
            box = ToolBox(ir=ir, store=store)
            cons = box.check_design_consistency()["per_board"][0]
            self.assertTrue(any(u["net"] == "I2C_SDA" for u in cons["unrouted_nets"]))
            self.assertTrue(any({s["net_a"], s["net_b"]} == {"3V3", "3.3V"} for s in cons["similar_nets"]))
            self.assertTrue(any(r["kind"] == "i2c_missing_pullup" for r in cons["functional_risks"]))
            self.assertTrue(any(r["kind"] == "control_pin_floating" for r in cons["functional_risks"]))
            self.assertTrue(any(d["ref"] == "R9" for d in cons["critical_dnp"]))

            out = offline_report(box, "板子外观完好电源灯亮，但上电不工作无响应", ir=ir)
            self.assertIn("隐蔽失效", out["report"]["summary"])
            self.assertTrue(any("115200" in h["observation"] for h in out["report"]["hypotheses"]))

    def test_stuck_and_drooping_waveforms_are_detected(self):
        with tempfile.TemporaryDirectory() as folder:
            p = Path(folder)
            (p / "stuck.csv").write_text("time_us,tx\n0,0\n10,0\n20,0\n30,0\n", encoding="utf-8")
            m_stuck = capture(p, {"file": "stuck.csv", "time": "time_us", "channel": "tx",
                                  "time_unit": "us", "unit": "logic", "window": [0, 30]})
            self.assertEqual(m_stuck["stuck_state"], "stuck_low")
            self.assertEqual(m_stuck["edge_count"], 0)

            (p / "droop.csv").write_text(
                "time_ms,vout_V\n" + "\n".join(f"{i},{3.3 - i * 0.12:.3f}" for i in range(12)) + "\n",
                encoding="utf-8",
            )
            m_droop = capture(p, {"file": "droop.csv", "time": "time_ms", "channel": "vout_V",
                                  "time_unit": "ms", "unit": "V", "window": [0, 11]})
            self.assertLess(m_droop["dc_drift_V"], -0.5)


if __name__ == "__main__":
    unittest.main()
