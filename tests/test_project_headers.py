"""Offline firmware folders should keep a verifiable path to each constant."""
import base64
from pathlib import Path
import tempfile
import unittest

from board_agent.intake import review
from board_agent.samples import bundle
from board_agent.session import SessionStore
from board_agent.tools import EvidenceStore, ToolBox

CALL = 'HAL_I2C_Master_Transmit(&hi2c1, EE_ADDR, buf, len, 100);'
ROOT = Path(__file__).resolve().parents[1]


def upload(name, body):
    return {"name": name, "data": base64.b64encode(body.encode()).decode()}


def toolset(src, headers):
    store = EvidenceStore()
    for i, (name, body) in enumerate([("App/Src/main.c", src), *headers.items()], 1):
        store.add({"id": f"E{i}", "name": name, "kind": "firmware", "raw": body.encode()})
    return ToolBox(store=store)


class ProjectConstants(unittest.TestCase):
    def test_nested_include_guard_and_source_trace(self):
        tb = toolset('#include "../Inc/device.h"\n' + CALL, {
            "App/Inc/device.h": '#ifndef DEVICE_H\n#define DEVICE_H\n#include "config.h"\n#define EE_ADDR DEVICE\n#endif',
            "App/Inc/config.h": '#pragma once\n#define DEVICE 0x50U',
            "App/Other/config.h": '#define DEVICE 0x30',
        })
        call = tb.parse_firmware_config("E1")["i2c_calls"][0]
        self.assertEqual(call["expected_wire_7bit"], "0x28")
        self.assertEqual([(s["evidence_id"], s["line_start"]) for s in call["definitions"]], [("E2", 4), ("E3", 2)])

    def test_shift_inside_header_preserved(self):
        tb = toolset('#include "sensor.h"\n' + CALL, {"sensor.h": "#define EE_ADDR (0x50 << 1)"})
        call = tb.parse_firmware_config("E1")["i2c_calls"][0]
        self.assertEqual(call["expected_wire_7bit"], "0x50")
        self.assertTrue(call["has_left_shift"])

    def test_unknown_conditional_and_shadowed_definitions_do_not_leak(self):
        src = '#include "sensor.h"\n' + CALL
        normal = "#define EE_ADDR 0x50"
        for code, headers in [
            (CALL, {"sensor.h": normal}),
            (CALL + '\n#include "sensor.h"', {"sensor.h": normal}),
            (src, {"sensor.h": "#if FEATURE\n" + normal + "\n#endif"}),
            (src, {"sensor.h": normal + "\n#undef EE_ADDR"}),
            (src, {"sensor.h": normal + "\n#define EE_ADDR 0x42"}),
            (src, {"sensor.h": "#define EE_ADDR KEY_TOKEN\n#define KEY_TOKEN 12"}),
            (src, {"sensor.h": "#define EE_ADDR A\n#define A EE_ADDR"}),
            (src, {"App/A/sensor.h": normal, "App/B/sensor.h": "#define EE_ADDR 0x42"}),
            ('#if 0\n#include "sensor.h"\n#endif\n' + CALL, {"sensor.h": normal}),
            ('#include "sensor.h"\n#undef EE_ADDR\n' + CALL, {"sensor.h": normal}),
        ]:
            with self.subTest(code=code, headers=headers):
                call = toolset(code, headers).parse_firmware_config("E1")["i2c_calls"][0]
                self.assertIsNone(call["address_arg"])

    def test_incremental_header_invalidates_previous_parse(self):
        tb = toolset('#include "sensor.h"\n' + CALL, {})
        self.assertIsNone(tb.parse_firmware_config("E1")["i2c_calls"][0]["address_arg"])
        tb.store.add({"id": "E2", "name": "sensor.h", "kind": "firmware", "raw": b"#define EE_ADDR 0x50"})
        tb.cross_check_interface()
        self.assertEqual(tb.firmware_analyses["E1"]["i2c_calls"][0]["address_arg"], 80)

    def test_header_and_call_appear_in_report_and_invalidate_together(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(tmp)
            payload = bundle("D")
            code = (ROOT / "examples/D/sensor.c").read_text("utf8").replace(
                "#define EEPROM_ADDR_7BIT 0x50", '#include "sensor.h"')
            payload["files"].extend([upload("Project/Core/Src/sensor.c", code),
                                     upload("Project/Core/Inc/sensor.h", "#define EEPROM_ADDR_7BIT 0x50U")])
            first = review({**payload, "mode": "offline"}, session_store=store)
            lead = first["report"]["hypotheses"][0]
            self.assertEqual(lead["rule_id"], "FW_I2C_ADDRESS_SHIFT")
            self.assertIn("E4", lead["evidence"])
            self.assertIn("E4:1-1", first["software_snippets"])
            changed = review({"session_id": first["session_id"], "mode": "offline",
                              "files": [upload("Project/Core/Inc/sensor.h", "#define EEPROM_ADDR_7BIT (0x50 << 1)")]},
                             session_store=store)
            self.assertNotIn("FW_I2C_ADDRESS_SHIFT", [h.get("rule_id") for h in changed["report"]["hypotheses"]])

    def test_uart_tied_to_included_constant_not_other_headers(self):
        with tempfile.TemporaryDirectory() as tmp:
            files = [bundle("B")["files"][1],
                     upload("app/main.c", '#include "options.h"\nvoid init(void) {\n huart1.Init.BaudRate = PORT_SPEED;\n}'),
                     upload("app/options.h", '#define PORT_SPEED 115200U'),
                     upload("unused.h", '#define USART1_BAUD 57600')]
            spec = bundle("B")["csv_specs"]["tx.csv"]
            spec.pop("probe", None)
            body = {"mode": "offline", "source": "synthetic", "files": files,
                    "csv_specs": {"tx.csv": {**spec, "point": "USART1_TX"}}}
            r = review(body, session_store=SessionStore(tmp))
            lead = r["report"]["hypotheses"][0]
            self.assertIn("115200", lead["observation"])
            self.assertEqual(set(lead["evidence"]), {"E1", "E2", "E3"})
            self.assertIn("E3:1-1", r["software_snippets"])
