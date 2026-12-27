"""Time-base, observability and cross-round tests for the reset workbench."""
import base64
from copy import deepcopy
import hashlib
import random
from tempfile import TemporaryDirectory
import unittest

from board_agent.evidence import _reset_analysis
from board_agent.intake import review
from board_agent.runtime import analyze_runtime_evidence
from board_agent.samples import bundle, replay
from board_agent.session import SessionStore
from board_agent.timing import pulse_power, reset_timeline, retest_gap, validate_sync


def capture(powers=None, *, end_low=False):
    times = [i / 1000 for i in range(25)]
    reset = [0 if 10 <= i < (25 if end_low else 14) else 3.3 for i in range(25)]
    return _reset_analysis(times, "NRST_V", reset, "V", "3V3_V", powers or [3.3] * 25, "V")


def align(raw, **updates):
    log = analyze_runtime_evidence("E1", "trace.log", raw.encode())
    spec = {"sync": {"log_sha256": log["sha256"], "log_ms": 100, "wave_ms": 0,
                     "max_delay_ms": 20, **updates}}
    return reset_timeline("E2", capture(), {"E1": log}, {"E2": {"spec": spec}})


class ResetTimingTests(unittest.TestCase):
    def test_units_signs_and_log_line_index(self):
        for raw in ("[116 ms] SYSTEM BOOT", "[116000 us] SYSTEM BOOT",
                    "[0.116 s] SYSTEM BOOT", '{"t_us":116000,"event":"boot"}'):
            t = align(raw)
            self.assertEqual((t["status"], t["offset_ms"]), ("linked", -100))
            e = t["events"][0]
            self.assertEqual((e["boot_line"], e["boot_ms"], e["delay_ms"]), (1, 16, 2))

    def test_no_guess_on_ambiguous_or_misaligned_timestamps(self):
        for raw, status in [
            ("[116] SYSTEM BOOT", "invalid"),
            ("[116 ms] SYSTEM BOOT\n[110 ms] SYSTEM BOOT", "invalid"),
            ("[116 ms] SYSTEM BOOT\n[117 ms] SYSTEM BOOT", "unmatched"),
            ("[101 ms] SYSTEM BOOT", "unmatched"),
            ("[210 ms] SYSTEM BOOT", "unmatched"),
            ('{"t_ms":116,"t_s":0.150,"event":"boot"}', "invalid"),
            ('{"t_ms":116,"event":"boot","run_id":"a"}\n{"t_ms":200,"event":"boot","run_id":"b"}', "invalid"),
        ]:
            with self.subTest(raw=raw):
                t = align(raw)
                self.assertEqual((t["status"], t["matched"]), (status, 0))
                self.assertNotIn("boot_line", t["events"][0])

    def test_hash_and_missing_timestamp_validation(self):
        t = align("[116 ms] SYSTEM BOOT", log_sha256="0" * 64)
        self.assertEqual(t["status"], "invalid")
        for invalid in (None, "", True, float("nan"), 0, -1, 60_001, 10**500):
            with self.assertRaises(ValueError):
                validate_sync({"log_sha256": "f" * 64, "wave_ms": 1,
                               "log_ms": 100, "max_delay_ms": invalid})

    def test_before_after_and_clipping(self):
        for when, order in [(9, "before"), (10, "same"), (11, "after")]:
            rail = [3.30] * 25
            rail[when] = 2.05
            w = capture(rail)
            self.assertEqual(w["reset_pulses"][0]["dip_order"], order)
            self.assertEqual(w["dip_before_or_at_reset"], order != "after")
        cut = capture(end_low=True)
        self.assertTrue(cut["reset_pulses"][0]["clipped_end"])
        self.assertIsNotNone(retest_gap(cut, capture()))

    def test_one_sweep_matches_independent_reference(self):
        rng = random.Random(15)
        times = [i / 1000 for i in range(3600)]
        rail = [rng.choice([3.3, 3.3, 3.28, 3.29, 2.5, 2.0]) for _ in times]
        pulses = [(i, i + 2) for i in range(10, len(times) - 10, 7)]
        for margin in [0.001, 0.05]:
            records = [{} for _ in pulses]
            self.assertEqual(pulse_power(times, rail, 3.3, pulses, records, margin), 2.0)
            for (s, e), row in zip(pulses, records):
                pad = round(margin * 1000)
                indices = range(max(0, s - pad), min(len(times), e + pad + 1))
                self.assertEqual(row["rail_min_V"], min(rail[k] for k in indices))
                first = next((k for k in indices if rail[k] < 2.85), None)
                self.assertEqual(row.get("dip_sample_ms"), first)

    def test_watchdog_with_only_dc_trace_needs_synchronized_reset(self):
        data = bundle("F2")
        data["files"] = [d for d in data["files"] if not d["name"].endswith(".csv")]
        raw = "time_ms,VDD_V\n" + "".join(f"{10*i},3.30\n" for i in range(300))
        data["files"].append({"name": "supply.csv", "data": base64.b64encode(raw.encode()).decode()})
        data["csv_specs"] = {"supply.csv": {"channel": "VDD_V", "time_unit": "ms", "unit": "V",
                                           "task": "dc", "point": "VDD"}}
        with TemporaryDirectory() as tmp:
            first = review({**data, "mode": "offline"}, session_store=SessionStore(tmp))
            report = first["report"]
            self.assertIn("缺少同步复位线", report["summary"])
            self.assertIn("同步采集 NRST", report["checks"][0]["instruction"])
            self.assertNotIn("烂板", report["summary"])
            second = review({**bundle("F2", 3), "session_id": first["session_id"], "mode": "offline"},
                            session_store=SessionStore(tmp))
            self.assertEqual(second["report"]["conclusion_status"], "hypothesis")

    def test_safety_check_precedes_software_profile(self):
        data = bundle("F2")
        with TemporaryDirectory() as tmp:
            result = review({**data, "mode": "offline", "description": "电源短路，发烫，反复重启"},
                            session_store=SessionStore(tmp))
        self.assertIn("短路", result["report"]["summary"])
        self.assertEqual(result["report"]["checks"][0]["id"], "check_power_off_short")

    def test_sparse_retest_rejected_then_dense_retest_accepted(self):
        first, sparse, dense = replay("F2")
        self.assertEqual(first["report"]["diagnostic"]["timelines"][0]["matched"], 3)
        self.assertIn("延迟 10 ms", first["markdown"])
        self.assertIn("4 条启动记录", first["report"]["summary"])
        self.assertIn("暂不通过验收", sparse["report"]["summary"])
        self.assertNotIn("烂板", dense["report"]["summary"])
        self.assertEqual(sparse["report"]["conclusion_status"], "hypothesis")
        self.assertIn("500 ms", sparse["report"]["checks"][0]["instruction"])
        self.assertTrue(dense["report"]["diagnostic"]["controlled_retest"])
        w = dense["report"]["diagnostic"]["signals"][-1]
        self.assertIn("5", str(w["readings"]))

    def test_changed_reference_and_missing_original_never_keep_an_old_match(self):
        with TemporaryDirectory() as tmp:
            store = SessionStore(tmp)
            data = bundle("F1")
            first = review({**data, "mode": "offline"}, session_store=store)
            self.assertEqual(first["report"]["diagnostic"]["timelines"][0]["matched"], 2)
            spec = deepcopy(first["csv_specs"])
            sync = next(iter(spec.values()))["sync"]
            sync["log_ms"] = 9000
            follow = {"mode": "offline", "session_id": first["session_id"], "description": "检查时间标记"}
            revised = review({**follow, "csv_specs": spec}, session_store=store)
            t = revised["report"]["diagnostic"]["timelines"][0]
            self.assertEqual(t["status"], "unmatched")
            removed = review({**follow, "excluded_shas": [sync["log_sha256"]]}, session_store=store)
            self.assertEqual(removed["report"]["diagnostic"]["timelines"][0]["status"], "invalid")
            self.assertEqual(store.load(first["session_id"]).rounds[0]["report"]["diagnostic"]["timelines"][0]["matched"], 2)

    def test_no_unrequested_alignment(self):
        self.assertEqual(reset_timeline("A", capture(), {}, {})["status"], "unlinked")
        log = hashlib.sha256(b"log").hexdigest()
        self.assertEqual(validate_sync({"log_sha256": log, "wave_ms": 0, "log_ms": -4,
                                        "max_delay_ms": 10})["log_ms"], -4)

    def test_channel_and_rail_must_stay_comparable(self):
        first = capture()
        for changes in [{"rail_channel": "5V"}, {"reset_channel": "RESET2"},
                        {"rail_nominal_V": 1.8}, {"max_gap_ms": 3}, {"rail_stable_during_reset": False}]:
            self.assertTrue(retest_gap(first, {**first, **changes}))
        self.assertIsNone(retest_gap(first, first))
