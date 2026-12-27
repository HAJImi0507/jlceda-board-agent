"""CLI transport contract and safeguards for model-generated design findings."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from board_agent import providers
from board_agent.agent import ReviewCancelled, _check_continuity, _complete, _requested_refs
from board_agent.eda_parser import BoardIR, Component, Document, pcb_connectivity_hints
from board_agent.report import ReportError, _location
from board_agent.web import Handler


def response(text="OK", **extra):
    doc = {"type": "result", "subtype": "success", "result": text, "is_error": False,
           "modelUsage": {"example-model": {}}, **extra}
    return SimpleNamespace(returncode=0, stdout=json.dumps(doc), stderr="")


class LocalCliTests(unittest.TestCase):
    def setUp(self):
        cli = patch.object(providers, "_claude_cli", return_value="configured-cli")
        cli.start()
        self.addCleanup(cli.stop)
        runner = patch.object(providers.subprocess, "run", return_value=response())
        self.run = runner.start()
        self.addCleanup(runner.stop)
        self.provider = providers.build("claude_cli", {"executable": "another", "base": "bad", "key": "key-value"})

    def test_only_text_via_stdin_in_fresh_directory(self):
        result = self.provider.complete("sys", [{"role": "user", "text": "R4-secret"}], [])
        self.assertEqual(result["model"], "example-model")
        self.assertEqual(self.provider.describe(), {"model": "example-model", "provider": "claude_cli"})
        args, kwargs = self.run.call_args
        cmd = args[0]
        self.assertEqual(cmd[0], "configured-cli")
        self.assertNotIn("R4-secret", repr(cmd))
        self.assertIn("R4-secret", kwargs["input"])
        self.assertNotIn("key-value", kwargs["input"])
        self.assertEqual(cmd[cmd.index("--tools")+1], "")
        for switch in ("--print", "--safe-mode", "--no-chrome", "--strict-mcp-config",
                       "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(switch, cmd)
        self.assertFalse(Path(kwargs["cwd"]).exists())
        self.assertFalse(kwargs.get("shell"))

    def test_no_automatic_cli_calls(self):
        with patch.object(providers, "build", side_effect=providers.ProviderError("off")) as build:
            providers.build_auto_candidates()
        self.assertNotIn("claude_cli", [call.args[0] for call in build.call_args_list])
        self.run.assert_not_called()

    def test_image_input_rejected_before_launch(self):
        with self.assertRaisesRegex(providers.ProviderError, "未发送图像"):
            self.provider.complete("", [{"images": ["fake-image"]}], [])
        self.run.assert_not_called()

    def test_text_only_tool_contract_and_call_limit(self):
        tools = [{"name": "check_design_consistency"}, {"name": "inspect_image_roi"}]
        self.provider.complete("sys", [], tools)
        self.assertEqual(json.loads(self.run.call_args.kwargs["input"])["tools"], tools[:1])
        self.provider.complete("sys", [{"role":"tool"}]*3, tools)
        request = json.loads(self.run.call_args.kwargs["input"])
        self.assertEqual(request["tools"], [])
        self.assertIn("不再请求工具", request["system"])

    def test_errors_hide_account_details(self):
        for keyword, hint in [("401", "授权"), ("rate limit", "限流"),
                              ("unknown option", "更新"), ("other", "未能完成")]:
            self.run.return_value = response(keyword + " PRIVATE-VALUE", is_error=True)
            with self.assertRaisesRegex(providers.ProviderError, hint) as raised:
                self.provider.complete("", [], [])
            self.assertNotIn("PRIVATE-VALUE", str(raised.exception))

    def test_malformed_partial_and_nonzero_result_rejected(self):
        for bad in [response(""), response("ok", subtype="error"),
                    SimpleNamespace(stdout="garbled", stderr="", returncode=0),
                    SimpleNamespace(stdout=response().stdout, stderr="", returncode=1)]:
            self.run.return_value = bad
            with self.assertRaises(providers.ProviderError):
                self.provider.complete("", [], [])

    def test_ping_requires_expected_text(self):
        self.run.return_value = response("login screen PRIVATE-VALUE")
        result = Handler.test_provider({"mode": "claude_cli"})
        self.assertFalse(result["ok"])
        self.assertNotIn("PRIVATE-VALUE", result["detail"])
        self.run.return_value = response("OK。")
        result = Handler.test_provider({"mode": "claude_cli"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["model"], "example-model")

    def test_missing_or_unavailable_cli(self):
        with patch.object(providers, "_claude_cli", return_value=None):
            with self.assertRaisesRegex(providers.ProviderError, "未找到"):
                providers.build("claude_cli")
        for error, message in [(OSError("private"), "启动"), (subprocess.TimeoutExpired("private", 10), "超时")]:
            self.run.side_effect = error
            with self.assertRaisesRegex(providers.ProviderError, message):
                self.provider.complete("", [], [])


class CliCancellationTests(unittest.TestCase):
    def test_cancel_before_start_never_launches_process(self):
        event = threading.Event()
        event.set()
        with patch.object(providers, "_claude_cli", return_value="unused"), \
                patch.object(subprocess, "Popen") as start, self.assertRaises(ReviewCancelled):
            _complete(providers.ClaudeCliProvider(), [], [], event)
        start.assert_not_called()

    def test_running_child_is_stopped_promptly(self):
        event = threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            timer = threading.Timer(0.4, event.set)
            timer.start()
            start = time.monotonic()
            try:
                with self.assertRaisesRegex(providers.ProviderError, "取消"):
                    providers._run_cli([sys.executable, "-c", "import time;time.sleep(15)"],
                                       "{}", folder, event, timeout=9)
            finally:
                timer.cancel()
                timer.join()
            self.assertLess(time.monotonic() - start, 6)

    def test_passes_valid_utf8_payload_without_argv(self):
        event = threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            proc = providers._run_cli([sys.executable, "-X", "utf8", "-c",
                                       "import sys;sys.stdout.write(sys.stdin.read())"],
                                      "原理图 D2", folder, event, timeout=10)
        self.assertEqual((proc.returncode, proc.stdout), (0, "原理图 D2"))

    def test_timeout_reaps_the_child(self):
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(subprocess.TimeoutExpired):
            providers._run_cli([sys.executable, "-c", "import time;time.sleep(15)"],
                               "{}", folder, threading.Event(), timeout=0.25)


class DesignEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.ir = BoardIR()
        doc = Document("PCB", "pcb")
        for index, ref in enumerate(["D2", "R4"]):
            comp = Component(str(index), ref, "PCB", "pcb", pads={"1": {"net": "LED_A"}, "2": {"net": "GND"}})
            doc.components[comp.id] = comp
        self.ir.add(doc)

    def test_briefing_only_includes_real_designators(self):
        rows = _requested_refs("d2 不亮，已查 D2、R4，R399 以及 foo_D2", self.ir)
        self.assertEqual([r["ref"] for r in rows], ["D2", "R4"])
        self.assertEqual(rows[0]["pads"]["1"], "LED_A")
        self.assertEqual(_requested_refs("D2", None), [])

    def test_multiple_valid_refs_get_actionable_error(self):
        with self.assertRaisesRegex(ReportError, "分别存在"):
            _location({"label": "端点", "ref": "D2、R4"}, "point", self.ir)
        with self.assertRaisesRegex(ReportError, "不在本轮工程"):
            _location({"label": "端点", "ref": "D2、R9"}, "point", self.ir)

    def test_ground_omission_has_no_physical_meaning(self):
        result = pcb_connectivity_hints(self.ir.documents[0])
        self.assertIn("LED_A", str(result["unrouted_nets"]))
        self.assertNotIn("GND", str(result["unrouted_nets"]))
        for text in ("GND 未列入说明地网络尚连续。", "地线不在清单，所以已导通。",
                     "GND 未列出，可见回流正常。"):
            with self.assertRaisesRegex(ReportError, "跳过地网"):
                _check_continuity({"summary": text, "hypotheses": []}, {"E3"})

    def test_no_unqualified_open_circuit_from_static_data(self):
        for text in ("LED 回路开路。", "实板已断开。", "地线连续。", "GND 已导通。"):
            with self.assertRaisesRegex(ReportError, "实板"):
                _check_continuity({"summary": "疑似漏布线",
                                   "hypotheses": [{"observation": text, "evidence": ["E1"]}]}, {"E3"})

    def test_qualified_observation_and_conditional_experiment(self):
        for fact in ("未检出走线，疑似回路开路。", "地网未列出不代表已导通。", "地线连续性待测。"):
            _check_continuity({"summary": fact, "hypotheses": [],
                               "checks": [{"expected_if_true": "回路开路"}]}, set())
