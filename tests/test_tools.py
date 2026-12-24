import base64
import io
import json
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from board_agent.eda_parser import parse_path
from board_agent.tools import TOOL_NAMES, EvidenceStore, ToolBox, ToolError

ROOT = Path(__file__).resolve().parent.parent
TPS = ROOT / "参考工程/TPS54331-DCDC/ProPrj_TPS54331降压 DCDC 3.3V_2026-12-07.epro"
STM = ROOT / "参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro"


def csv_evidence(store, path, name="tx.csv"):
    raw = Path(path).read_bytes()
    store.add({"id": "E1", "name": name, "kind": "csv", "raw": raw, "path": str(path),
               "sha256": "x"})
    return "E1"


class ToolBoxTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ir = parse_path(STM)
        cls.store = EvidenceStore()
        cls.box = ToolBox(ir=cls.ir, store=cls.store)

    def test_only_the_nine_read_only_tools_exist(self):
        self.assertEqual(TOOL_NAMES, {"query_components", "trace_net_topology",
                                      "check_design_consistency", "analyze_waveform",
                                      "parse_firmware_config", "inspect_image_roi",
                                      "lookup_fault_knowledge", "analyze_runtime",
                                      "cross_check_interface"})
        with self.assertRaises(ToolError):
            self.box.call("run_shell", {"cmd": "rm -rf /"})
        with self.assertRaises(ToolError):
            self.box.call("write_file", {"path": "x", "data": "y"})

    def test_query_components_by_designator_and_net(self):
        result = self.box.query_components(designator="U1")
        self.assertTrue(result["matches"])
        self.assertEqual(result["matches"][0]["ref"], "U1")
        by_net = self.box.query_components(net="PA9_TX")
        self.assertTrue(by_net["matches"])
        self.assertTrue(all("pcb_pads" in m for m in by_net["matches"]))

    def test_query_components_dnp_only(self):
        result = self.box.query_components(dnp_only=True)
        self.assertIn("matches", result)

    def test_trace_net_topology_reports_both_domains(self):
        result = self.box.trace_net_topology("PA9_TX")
        self.assertTrue(result["found"])
        self.assertTrue(result["pcb_pads"])
        self.assertIn("unresolved", result)
        self.assertTrue(result["routing"])
        entry = result["routing"][0]
        for key in ("straight_total_mil", "arc_total_mil", "via_count", "layers",
                    "longest_segments", "vias", "has_pour"):
            self.assertIn(key, entry)

    def test_trace_unknown_net_refuses_to_invent(self):
        result = self.box.trace_net_topology("NOT_A_NET")
        self.assertFalse(result["found"])
        self.assertIn("不在本轮工程中", result["note"])

    def test_check_design_consistency_shape(self):
        result = self.box.check_design_consistency()
        self.assertFalse(result["cross_board"])
        board = result["per_board"][0]
        for key in ("schematic_only", "pcb_only", "net_mismatches", "dnp", "not_in_bom",
                    "ambiguous_refs", "single_pin_nets", "decoupling_far",
                    "unresolved_pins", "counts"):
            self.assertIn(key, board)

    def test_ambiguous_designator_is_flagged_not_collapsed(self):
        ir = parse_path(TPS)
        box = ToolBox(ir=ir, store=EvidenceStore())
        result = box.query_components(designator="-")
        self.assertEqual(len(result["matches"]), 2)
        self.assertTrue(all(m["ambiguous"] for m in result["matches"]))


class WaveformToolTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name)

    def tearDown(self):
        self.dir.cleanup()

    def _store(self, name, text):
        target = self.path / name
        target.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        store = EvidenceStore()
        csv_evidence(store, target, name)
        return ToolBox(store=store)

    def test_uart_baud_and_standard_rate_fit(self):
        rows = ["time_us,tx"]
        t = 0.0
        for level in (1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1, 1):
            for _ in range(10):
                rows.append(f"{t:.1f},{level}")
                t += 10.4
        box = self._store("tx.csv", "\n".join(rows) + "\n")
        result = box.analyze_waveform("E1", task="uart")
        self.assertAlmostEqual(result["baud"], 9615, delta=50)
        self.assertAlmostEqual(result["bit_us"], 104, delta=1)
        self.assertTrue(result["baud_candidates"])
        self.assertEqual(result["baud_candidates"][0]["baud"], 9600)
        self.assertIn("idle_before_frame_us", result)

    def test_missing_units_blocks_numbers(self):
        box = self._store("plain.csv", "time,ch\n0,1\n1,2\n2,3\n")
        result = box.analyze_waveform("E1")
        self.assertIn("missing_units", result)
        self.assertNotIn("mean_V", result)
        self.assertNotIn("vpp_mV", result)

    def test_units_from_headers_are_accepted(self):
        box = self._store("ripple.csv", "time_us,out_mV\n0,10\n1,12\n2,9\n3,11\n")
        result = box.analyze_waveform("E1", task="ripple")
        self.assertNotIn("missing_units", result)
        self.assertAlmostEqual(result["vpp_mV"], 3, delta=0.01)
        self.assertGreater(result["actual_sample_rate_Hz"], 0)

    def test_unknown_channel_is_refused(self):
        box = self._store("tx.csv", "time_us,tx\n0,1\n1,0\n")
        with self.assertRaises(ToolError):
            box.analyze_waveform("E1", channel="nope")

    def test_window_is_honoured(self):
        box = self._store("tx.csv", "time_us,vin_V\n0,1\n1,2\n2,3\n3,4\n")
        result = box.analyze_waveform("E1", window=[1, 2])
        self.assertEqual(result["samples"], 2)


class FirmwareToolTests(unittest.TestCase):
    def _box(self, name, raw):
        store = EvidenceStore()
        store.add({"id": "E2", "name": name, "kind": "firmware", "raw": raw})
        return ToolBox(ir=parse_path(STM), store=store)

    def test_ioc_pins_and_baud(self):
        text = ("PA9.Mode=USART1_TX\nPA9.Signal=USART1_TX\n"
                "USART1.BaudRate=115200\nPA13.Mode=SYS_JTMS-SWDIO\n")
        result = self._box("board.ioc", text.encode()).parse_firmware_config("E2")
        self.assertEqual(result["pins"]["PA9"]["firmware"]["Signal"], "USART1_TX")
        self.assertEqual(result["baud"][0]["baud"], 115200)

    def test_gbk_source_is_decoded(self):
        text = "#define BaudRate 9600\n// 串口配置\n"
        result = self._box("main.c", text.encode("gb18030")).parse_firmware_config("E2")
        self.assertEqual(result["baud"][0]["baud"], 9600)

    def test_pin_function_conflict_is_reported(self):
        text = "PA9.Signal=USART1_TX\n"
        result = self._box("board.ioc", text.encode()).parse_firmware_config("E2")
        record = result["pins"]["PA9"]
        self.assertIn("PA9_TX", record["board_nets"])
        self.assertFalse(record["conflict"])


class ImageToolTests(unittest.TestCase):
    def test_roi_is_registered_as_new_evidence(self):
        buffer = io.BytesIO()
        Image.new("RGB", (4000, 3000), "white").save(buffer, "JPEG")
        store = EvidenceStore()
        store.add({"id": "E1", "name": "board.jpg", "kind": "image",
                   "raw": buffer.getvalue()})
        with tempfile.TemporaryDirectory() as folder:
            box = ToolBox(store=store, workspace=Path(folder))
            result = box.inspect_image_roi("E1", 0.1, 0.1, 0.3, 0.3, "检查 U3 焊点")
            self.assertEqual(result["evidence_id"], "E1-ROI-1")
            self.assertGreaterEqual(max(result["size"]), 1200)
            self.assertIn("E1-ROI-1", store.ids())
            saved = Path(store.get("E1-ROI-1")["path"])
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.parent.name, "rois")

    def test_roi_rejects_out_of_range_coordinates(self):
        store = EvidenceStore()
        buffer = io.BytesIO()
        Image.new("RGB", (100, 100)).save(buffer, "PNG")
        store.add({"id": "E1", "name": "b.png", "kind": "image", "raw": buffer.getvalue()})
        box = ToolBox(store=store)
        with self.assertRaises(ToolError):
            box.inspect_image_roi("E1", 0.5, 0.1, 0.2, 0.4, "反向框选")
        with self.assertRaises(ToolError):
            box.inspect_image_roi("E1", 0, 0, 2, 2, "越界")


if __name__ == "__main__":
    unittest.main()
