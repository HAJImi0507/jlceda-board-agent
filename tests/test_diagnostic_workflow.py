"""End-to-end upload desk regressions. Synthetic cases exercise real parsers, never canned answers."""
import base64
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

from board_agent import runtime
from board_agent.intake import review, validate_measurements
from board_agent.samples import STAGES, bundle, replay
from board_agent.session import SessionStore
from board_agent.web import sample_bundle

ROOT = Path(__file__).resolve().parents[1]


def upload(name, raw):
    if isinstance(raw, str):
        raw = raw.encode()
    return {"name": name, "data": base64.b64encode(raw).decode()}


class GuidedReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cases = {k: replay(k) for k in STAGES}

    def test_allowlist_and_progression(self):
        for invalid in ("../A", "F", "F0", "AB", "__file__"):
            with self.assertRaises(ValueError):
                sample_bundle(invalid)
        for stage in (0, 4, -1, True, "2"):
            with self.assertRaises(ValueError):
                sample_bundle("B", stage)
        for key, rounds in self.cases.items():
            with self.subTest(key=key):
                self.assertEqual(len(rounds), len(STAGES[key]))
                self.assertNotIn("expected_rule", bundle(key)["description"])
                self.assertNotIn("after.csv", [file["name"] for file in bundle(key)["files"]])
                for number, result in enumerate(rounds, 1):
                    self.assertEqual(result["sample"]["stage"], number)
                    self.assertEqual(result["round"], number)
                    self.assertEqual(result["source"], "synthetic")
                    self.assertEqual(result["engine"], "offline")
                    self.assertIn("模拟数据", result["markdown"][:100])
                    self.assertTrue(all(len(step["summary"]) <= 250 for step in result["trace"]))
                    expect_success = key in {"B", "D", "E", "F2", "G"} and number == len(rounds)
                    report = result["report"]
                    self.assertEqual(report["conclusion_status"], "confirmed" if expect_success else "hypothesis")
                    self.assertEqual(report["diagnostic"]["controlled_retest"], expect_success)
                    self.assertEqual(len(report["diagnostic"]["signals"]),
                                     sum(e["kind"] == "csv" for e in result["evidence"]))
                    if expect_success:
                        self.assertTrue(report["checks"][0]["id"].startswith("verify_"))
                    if number > 1:
                        self.assertEqual(report["diagnostic"]["changes"]["previous_round"], number - 1)
                    for fact in report["diagnostic"]["facts"]:
                        self.assertIn(fact["fact_id"], result["markdown"])
                        self.assertTrue(set(fact["evidence_ids"]) <= {c["id"] for c in result["evidence"]})

    def test_a_reads_both_rails_and_scopes_eda_before_diagnosis(self):
        a, b = self.cases["A"]
        self.assertEqual(len(a["board_options"]), 2)
        self.assertEqual([board["board"] for board in a["consistency"]["per_board"]], ["2.0"])
        self.assertNotIn("TPS5433 降压 错误", a["markdown"])
        self.assertEqual(a["report"]["checks"][0]["id"], "measure_en")
        self.assertIn("VIN 5.197 V", a["report"]["summary"])
        self.assertIn("VOUT 0.017 V", a["report"]["summary"])
        self.assertIn("EN", b["report"]["summary"])
        self.assertEqual(b["report"]["checks"][0]["id"], "compare_en")
        self.assertEqual(b["report"]["hypotheses"][0]["location"]["net"], "EN")
        self.assertIn("en.csv", b["report"]["diagnostic"]["changes"]["added"])

    def test_b_receiver_then_bound_retest(self):
        one, two, three = self.cases["B"]
        loc = one["report"]["hypotheses"][0]["location"]
        self.assertEqual((loc["ref"], loc["pin"], loc["net"]), ("H4", "15", "PA9_TX"))
        self.assertEqual(one["report"]["checks"][0]["id"], "check_receiver")
        self.assertIn("115200", two["report"]["summary"])
        self.assertIn("9615", two["report"]["summary"])
        self.assertEqual(two["report"]["checks"][0]["id"], "check_receiver_retest")
        self.assertNotIn("尚未取得接收端", three["markdown"])
        self.assertEqual(three["measurements"][-1]["capture_sha256"],
                         next(e["sha256"] for e in one["evidence"] if e["kind"] == "csv"))

    def test_c_compares_conditions_without_claiming_a_root_cause(self):
        one, two = self.cases["C"]
        self.assertIn("+60.00 mV", one["report"]["summary"])
        self.assertIn("未对齐", one["report"]["summary"])
        self.assertEqual(two["report"]["checks"][0]["id"], "repeat_scope")
        self.assertEqual(two["report"]["diagnostic"]["changes"]["settings_changed"],
                         ["baseline.csv", "suspect.csv"])

    def test_d_new_evidence_not_future_answers(self):
        one, two, three = self.cases["D"]
        self.assertNotIn("sensor.c", one["markdown"])
        self.assertNotIn("after.csv", two["markdown"])
        self.assertIn("0x28", one["report"]["summary"])
        self.assertTrue(one["report"]["checks"][0]["id"].startswith("check_i2c_nack"))
        self.assertEqual(two["report"]["hypotheses"][0]["rule_id"], "FW_I2C_ADDRESS_SHIFT")
        self.assertIn("Sensor_Probe", two["markdown"])
        self.assertEqual(len(three["report"]["hypotheses"]), 1)
        self.assertIn("0x50 ACK", three["report"]["summary"])
        self.assertEqual({fact["trust_level"] for fact in three["report"]["diagnostic"]["facts"]},
                         {"static_intent", "physical_measured", "controlled_retest"})

    def test_reset_and_rs485_differential_diagnosis(self):
        for key, rule in (("E", "FW_CLOCK_TREE_SCALE_MISMATCH"), ("F1", "HW_BROWNOUT_POWER_DROP"),
                          ("F2", "FW_WATCHDOG_RESET_LOOP"), ("G", "FW_RS485_DE_TIMING")):
            first = self.cases[key][0]["report"]
            self.assertEqual(first["hypotheses"][0]["rule_id"], rule)
            self.assertNotEqual(first["checks"][0]["id"], "check_power_off_short")
        self.assertIn("2.10 V", self.cases["F1"][0]["markdown"])
        self.assertIn("3.29 V", self.cases["F2"][0]["markdown"])

    def test_h_wraps_gnu_sections_and_keeps_fault_location(self):
        report = self.cases["H"][0]["report"]
        self.assertEqual(report["hypotheses"][0]["rule_id"], "FW_BOOTLOADER_VTOR_MISMATCH")
        fault = next(h for h in report["hypotheses"] if h.get("rule_id") == "FW_HARDFAULT_CONTEXT")
        self.assertIn("App_MainLoop(+0x14)", fault["observation"])
        self.assertIn("E3", fault["evidence"])
        self.assertIn("不含源码行号", fault["observation"])

    def test_cli_replay_and_through(self):
        run = subprocess.run([sys.executable, "-X", "utf8", "-m", "board_agent",
                              "--demo", "G", "--through", "1", "--json"],
                             cwd=ROOT, capture_output=True, encoding="utf-8", timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        rounds = json.loads(run.stdout)
        self.assertEqual(len(rounds), 1)
        self.assertEqual(rounds[0]["report"]["conclusion_status"], "hypothesis")


class DeskBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.store = SessionStore(Path(self.tmp))

    def run_desk(self, **data):
        return review({"description": "补充证据", "mode": "offline", **data}, session_store=self.store)

    def test_unknown_board_blocks_location_and_scope_can_be_cleared(self):
        with self.assertRaisesRegex(ValueError, "板号"):
            self.run_desk(**{**bundle("A"), "target_board": "an unknown board"})
        result = self.run_desk(**bundle("A"))
        state = self.store.load(result["session_id"]).state
        self.assertEqual({doc["board"] for doc in state["design_index"]["documents"]}, {"2.0"})
        after = self.run_desk(session_id=result["session_id"], target_board="")
        self.assertTrue(after["report"]["diagnostic"]["changes"]["board_changed"])
        self.assertEqual(len(after["consistency"]["per_board"]), 2)

    def test_synchronous_rails_require_independent_units(self):
        for header, row, expected in (("VOUT_mV", "20", True), ("VOUT", "0.02", False),
                                      ("VOUT_V", "1.3", False), ("VOUT_V", "-3.3", False)):
            raw = f"time_ms,VIN_V,{header}\n0,5,{row}\n1,5,{row}\n2,5,{row}\n"
            res = self.run_desk(files=[upload("rails.csv", raw)])
            self.assertEqual(res["report"]["checks"][0]["id"] == "measure_en", expected)
            if header == "VOUT":
                self.assertTrue(any("未纳入" in msg for msg in res["warnings"]))
        split = self.run_desk(files=[upload("in.csv", "time_us,VIN_V\n0,5\n1,5\n"),
                                     upload("out.csv", "time_us,VOUT_V\n0,0\n1,0\n")])
        self.assertNotIn("同窗均值", split["report"]["summary"])

    def test_safety_check_distinguishes_zero_ohms_and_termination(self):
        for text, short in [("RS485 终端电阻 120 Ω", False), ("测得 10.0Ω", False),
                            ("0Ω 跳线位置", False), ("VOUT 对地 0.1 Ω", True),
                            ("VIN 对地 0 Ω", True), ("芯片冒烟", True)]:
            r = self.run_desk(description=text)
            self.assertEqual(r["report"]["checks"][0]["id"] == "check_power_off_short", short, text)

    def test_no_stale_context_or_reappearing_attachments(self):
        r1 = self.run_desk(**bundle("B"))
        sid = r1["session_id"]
        digests = [i["sha256"] for i in r1["evidence"] if i.get("sha256")]
        self.run_desk(session_id=sid, excluded_shas=digests, description="")
        r3 = self.run_desk(session_id=sid)
        self.assertNotIn("design_index", self.store.load(sid).state)
        self.assertEqual([e["id"] for e in r3["evidence"]], ["E0"])
        r4 = self.run_desk(session_id=sid, restored_shas=digests)
        self.assertEqual(len(r4["evidence"]), 3)

    def test_failed_later_retest_supersedes_an_earlier_pass(self):
        r1 = self.run_desk(**bundle("G"))
        sid = r1["session_id"]
        second = bundle("G", 2)
        r2 = self.run_desk(**second, session_id=sid)
        self.assertEqual(r2["report"]["conclusion_status"], "confirmed")
        second["measurements"][0]["passed"] = False
        r3 = self.run_desk(session_id=sid, measurements=second["measurements"])
        self.assertEqual(r3["report"]["conclusion_status"], "hypothesis")
        self.assertTrue(any("替代" in w for w in r3["warnings"]))
        self.assertTrue(any(card.get("stale") for card in r3["evidence"]))

    def test_inconsistent_ripple_setup_and_invalid_input(self):
        r1 = self.run_desk(**bundle("C"))
        data = bundle("C", 2)
        for setting in data["csv_specs"].values():
            setting["setup"]["sample_rate_Hz"] = 10_000_000
        r2 = self.run_desk(**data, session_id=r1["session_id"])
        self.assertIn("采样率与时间列不符", r2["report"]["summary"])
        for value in (-1, "NaN", float("inf"), True, []):
            with self.assertRaises(ValueError):
                self.run_desk(csv_specs={"x": {"setup": {"input_V": value}}})
        with self.assertRaises(ValueError):
            self.run_desk(csv_specs={"x": {"channel": "A", "secondary_channel": "A"}})
        with self.assertRaises(ValueError):
            validate_measurements([{"point": "RX", "metric": "uart_config", "receiver_baud": 9600.5}])

    def test_bound_retest_is_mandatory(self):
        data = bundle("B")
        data["measurements"] = bundle("B", 3)["measurements"]
        del data["measurements"][0]["capture_sha256"]
        result = self.run_desk(**data)
        self.assertEqual(result["report"]["conclusion_status"], "hypothesis")
        self.assertIn("未绑定", result["markdown"])

    def test_memory_only_zip_and_sdkconfig_never_persist_originals(self):
        memory = BytesIO()
        token = "dummyValueThatShouldNeverBeRetained"
        with zipfile.ZipFile(memory, "w") as zf:
            zf.writestr("sdkconfig", f'CONFIG_WIFI_PASSWORD="{token}"')
            zf.writestr("uart.log", f'password={token}')
            zf.writestr("rail.csv", "time_ms,vin_V\n0,5\n1,5\n")
        r = self.run_desk(description=f"password={token}", files=[upload("lab.zip", memory.getvalue())],
                          memory_only_software=True)
        state = self.store.load(r["session_id"]).state
        self.assertEqual(len(r["memory_only_shas"]), 2)
        self.assertEqual(len(state["blobs"]), 1)
        self.assertNotIn("software_snippets", state["rounds"][0])
        for file in Path(self.tmp).rglob("*"):
            if file.is_file():
                self.assertNotIn(token.encode(), file.read_bytes())

    def test_restore_snippets_only_for_persisted_files(self):
        for private in (True, False):
            r = self.run_desk(**bundle("H"), memory_only_software=private)
            self.assertTrue(r["software_snippets"])
            state = self.store.load(r["session_id"]).state
            self.assertEqual(bool(state["rounds"][0].get("software_snippets")), not private)

    def test_corrupted_history_is_not_silently_reused(self):
        res = self.run_desk(files=[upload("a.csv", "time_ms,vin_V\n0,0\n1,1\n")])
        session = self.store.load(res["session_id"])
        sha = next(iter(session.state["blobs"]))
        session.blob_path(sha).write_bytes(b"unexpected")
        with self.assertRaisesRegex(ValueError, "内容已更改"):
            self.run_desk(session_id=session.id)
        self.assertEqual(len(self.store.load(session.id).rounds), 1)

    def test_no_guess_for_overlapping_maps_or_address_outside_section(self):
        text = b".text.foo\n             0x08000040    0x10 a.o\n             0x08000001    stray\n"
        data = runtime.parse_symbol_map("E1", "app.map", text)
        self.assertEqual(data["symbol_count"], 1)
        self.assertIsNone(runtime.resolve_address_in_maps(0x08000001, {"E1": data}))
        self.assertIsNone(runtime.resolve_address_in_maps(0x08000050, {"E1": data}))
        self.assertIsNone(runtime.resolve_address_in_maps(0x08000042, {"E1": data, "E2": data}))
        self.assertEqual(runtime.resolve_address_in_maps(0x08000043, {"E1": data})["offset"], 2)
