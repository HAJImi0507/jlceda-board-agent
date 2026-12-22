"""Tests for the local PCB/PCBA fault knowledge base and tool integration."""
import json
import unittest

from board_agent.agent import run_agent
from board_agent.knowledge import (
    VALID_BOARD_CLASSES,
    VALID_DOMAINS,
    VALID_TIERS,
    catalog_stats,
    load_catalog,
    lookup_fault_knowledge,
)
from board_agent.offline import offline_report
from board_agent.providers import ScriptedProvider
from board_agent.report import CATEGORIES
from board_agent.tools import EvidenceStore, ToolBox, ToolError


class FaultCatalogIntegrityTests(unittest.TestCase):
    def test_catalog_schema_and_coverage(self):
        catalog = load_catalog()
        faults = catalog["faults"]
        self.assertGreaterEqual(len(faults), 68)
        stats = catalog_stats()
        self.assertEqual(stats["total"], len(faults))
        self.assertGreaterEqual(stats["by_tier"].get("niche", 0), 30)
        self.assertGreaterEqual(stats["lab_escalation_count"], 14)
        for dom in VALID_DOMAINS:
            self.assertGreaterEqual(stats["by_domain"].get(dom, 0), 4, dom)

        seen_ids = set()
        for item in faults:
            fid = item["id"]
            self.assertNotIn(fid, seen_ids, f"duplicate fault id {fid}")
            seen_ids.add(fid)
            for field in ("name", "mechanism", "repair", "revision", "verify", "false_positive_guard"):
                self.assertTrue(isinstance(item.get(field), str) and item[field].strip(),
                                f"{fid} missing {field}")
            self.assertIn(item["domain"], VALID_DOMAINS)
            self.assertIn(item["tier"], VALID_TIERS)
            self.assertIn(item["board_class"], VALID_BOARD_CLASSES)
            self.assertIn(item["category"], CATEGORIES)
            self.assertTrue(item["symptom_keywords"])
            self.assertTrue(item["discriminating_checks"])
            for chk in item["discriminating_checks"]:
                self.assertTrue(chk["instruction"].strip())
                self.assertTrue(chk["expected_if_true"].strip())
                self.assertTrue(chk["expected_if_false"].strip())

    def test_codex_hardware_safety_redlines_present(self):
        by_id = {f["id"]: f for f in load_catalog()["faults"]}
        # High-voltage discharge must warn against direct metal shorting
        meas = by_id["MEAS_NON_ISOLATED_GROUND_LOOP"]["discriminating_checks"][0]["instruction"]
        self.assertIn("泄放电阻", meas)
        self.assertNotIn("短接放电 5 秒", meas)
        # Half-bridge Vgs must require isolated/differential probe
        mos = by_id["PHY_MOSFET_VGS_BODY_MILLER"]["discriminating_checks"][0]["instruction"]
        self.assertIn("差分探头", mos)
        # SWD erase must warn to confirm rebuild/backup first
        swd = by_id["FW_SWD_JTAG_LOCKOUT"]["repair"]
        self.assertIn("备份", swd)
        # MLCC flex crack orientation: long axis parallel to bend edge
        mlcc_rev = by_id["ASM_MLCC_FLEX_CRACK"]["revision"]
        self.assertIn("长轴平行于折弯", mlcc_rev)
        # I2C rise time per spec 30%-70%
        i2c = by_id["SCH_I2C_MISSING_PULLUP"]["discriminating_checks"][0]["instruction"]
        self.assertIn("30%–70%", i2c)
        # MLCC in related_components for both MLCC physics entries
        self.assertIn("MLCC", by_id["PHY_MLCC_DC_BIAS_DERATING"]["related_components"])
        self.assertIn("MLCC", by_id["PHY_LDO_ESR_OSCILLATION"]["related_components"])


class FaultKnowledgeLookupTests(unittest.TestCase):
    def test_niche_and_common_symptoms_retrieve_expected_playbooks(self):
        cases = [
            ("断电后3V3还有2V残留电压，电源灯微亮，芯片无法彻底复位", "PHY_ESD_BACKPOWER_PHANTOM"),
            ("0402 10uF 6.3V MLCC在直流偏压下纹波很大且瞬态掉电", "PHY_MLCC_DC_BIAS_DERATING"),
            ("AMS1117 LDO换了陶瓷电容后输出出现高频正弦波自激振荡", "PHY_LDO_ESR_OSCILLATION"),
            ("I2C 死锁，I2C_SDA 一直被拉低，软复位无效，拔电重上电才好", "PHY_I2C_BUS_LOCKUP_SDA_LOW"),
            ("WLCSP芯片一照闪光灯或开盖见光就重启，盖壳正常", "PHY_WLCSP_PHOTOELECTRIC"),
            ("轻载时DCDC板子发出滋滋啸叫声，PFM跳频共振", "PHY_MLCC_PIEZO_SINGING"),
            ("BGA常温正常，热风枪一吹受热就死机，冷却后又恢复，疑似枕头效应", "ASM_BGA_HEAD_IN_PILLOW"),
            ("沉金板ENIG轻微弯折跌落就焊盘脆断，疑似黑盘", "ASM_ENIG_BLACK_PAD"),
            ("高湿环境下高压过孔间内层漏电，疑似CAF导电阳极丝", "FAB_CAF_MIGRATION"),
            ("潮湿冷凝板面出现树枝状枝晶漏电，洗板恢复，疑似电化学迁移ECM", "FAB_SURFACE_ECM_DENDRITE"),
            ("纯锡连接器细间距偶发瞬态短路，复测又正常，疑似锡须", "FAB_TIN_WHISKERS"),
            ("QFN下方助焊剂残留吸潮漏电导致ADC漂移，洗板烘干就好了", "ASM_FLUX_RESIDUE_LEAKAGE"),
            ("Type-C口用A转C线有电，换C转C线完全没5V，CC1 CC2缺5.1k下拉", "SCH_USBC_CC_MISSING"),
            ("晶振常温正常但高温停振，怀疑负性阻抗裕量不足", "PHY_XTAL_NEG_RESISTANCE"),
            ("用1X示波器探头一点晶振就停振，拿开探头又正常", "MEAS_PROBE_LOAD_STOPS_XTAL"),
            # Newly added comprehensive domains
            ("ESP32板载天线净空区没挖空导致Wi-Fi信号差RSSI低蓝牙距离短", "PCB_RF_ANTENNA_DETUNE_KEEPOUT"),
            ("ESP32一连WiFi发数据就Brownout重启，峰值电流引起供电掉电", "PHY_RF_TX_PEAK_CURRENT_BROWNOUT"),
            ("24V长供电线热插拔一插电就烧输入DCDC芯片，疑似过压尖峰", "SCH_HOTPLUG_INRUSH_OVERVOLTAGE"),
            ("锂电池TP4056充电灯闪烁充不进电，NTC异常且电池0V过放保护", "PHY_BATTERY_BMS_CHARGER_LOCK"),
            ("MΩ分压电阻直连MCU SAR ADC导致读数偏低和多通道串扰", "PHY_ADC_SOURCE_IMPEDANCE_NOISE"),
            ("继电器一吸合电磁阀通断电弧干扰导致MCU复位花屏", "PHY_INDUCTIVE_RELAY_MOTOR_EMI"),
            ("TF卡和SPI Flash挂载失败读ID返回0xFFFFFF，疑似缺上拉或掉电损坏", "FW_FLASH_SD_POWER_LOSS_CORRUPT"),
            ("插电脑报未知USB设备描述符请求失败，D+缺1.5k上拉", "SCH_USB_ENUM_DP_DM_PULL_ESD"),
            ("FPC屏幕排线插反上下接反触点氧化微动腐蚀导致屏幕不亮", "ASM_CONNECTOR_FPC_FRETTING"),
            ("铝电解电容鼓包干涸导致低温不开机冬天不启动", "PHY_ALUMINUM_CAP_DRYOUT_ESR"),
            ("PC817光耦隔离通信边沿太慢CTR衰减导致串口隔离乱码", "PHY_OPTOCOUPLER_CTR_AGING"),
            ("无铅BGA拧螺丝跌落角部开路，疑似焊盘坑裂Pad Cratering", "FAB_BGA_PAD_CRATERING"),
            ("串万用表mA档测电流就掉电重启，疑似Burden Voltage压降", "MEAS_ALIASING_OR_BURDEN_VOLTAGE"),
        ]
        for symptom, expected_id in cases:
            res = lookup_fault_knowledge(symptom=symptom, include_niche=True, limit=3)
            top_ids = [m["id"] for m in res["matches"][:2]]
            self.assertIn(expected_id, top_ids, f"symptom={symptom!r}, got={top_ids}")

    def test_context_terms_do_not_crowd_out_real_symptoms(self):
        # Codex #5: "3.3V 正常，下载失败" must rank SWD lockout #1, not voltage-level mismatch
        res_swd = lookup_fault_knowledge(symptom="3.3V 正常，下载失败", limit=3)
        self.assertEqual(res_swd["matches"][0]["id"], "FW_SWD_JTAG_LOCKOUT", res_swd["matches"])

        # Codex #5: "UART 乱码" must rank baud/clock mismatch #1, not TX-TX swap
        res_uart = lookup_fault_knowledge(symptom="UART 乱码", limit=3)
        self.assertEqual(res_uart["matches"][0]["id"], "FW_UART_BAUD_CLOCK_TREE", res_uart["matches"])

    def test_strict_parameter_validation_returns_tool_error(self):
        box = ToolBox(store=EvidenceStore())
        bad_calls = [
            {"domain": "invalid_domain"},
            {"domain": 123},
            {"board_class": ["A"]},
            {"symptom": 42},
            {"include_niche": "false"},
            {"limit": 0},
            {"limit": True},
            {"limit": "5"},
        ]
        for args in bad_calls:
            with self.assertRaises(ToolError, msg=f"Expected ToolError for {args!r}"):
                box.call("lookup_fault_knowledge", args)

    def test_filters_and_verify_field_exposed(self):
        with_niche = lookup_fault_knowledge(domain="device_physics", include_niche=True, limit=10)
        self.assertGreaterEqual(with_niche["matched"], 8)
        self.assertTrue(all(m["domain"] == "device_physics" for m in with_niche["matches"]))
        self.assertTrue(all(m["verify"].strip() for m in with_niche["matches"]))


class FaultKnowledgeIntegrationTests(unittest.TestCase):
    def test_offline_niche_backpower_and_lab_escalation_boundaries(self):
        store = EvidenceStore()
        desc = "板子主电源断电后3V3仍有2.1V残留电压，电源灯微亮，且BGA受热就死机冷却恢复，疑似枕头效应"
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": desc})
        box = ToolBox(ir=None, store=store)
        out = offline_report(box, desc, ir=None)
        rep = out["report"]
        self.assertEqual(rep["conclusion_status"], "hypothesis")
        self.assertTrue(any("lookup_fault_knowledge" == s["tool"] for s in out["trace"]))
        obs_all = " ".join(h["observation"] for h in rep["hypotheses"])
        self.assertIn("PHY_ESD_BACKPOWER_PHANTOM", obs_all)
        self.assertIn("ASM_BGA_HEAD_IN_PILLOW", obs_all)
        self.assertTrue(
            any("BGA 枕头效应" in n and ("X-Ray" in n or "Micro-CT" in n)
                for n in rep["out_of_scope_notes"]),
            rep["out_of_scope_notes"],
        )
        # Verify post-repair verification field comes from explicit `verify`, not fault symptom
        hip_hyp = next(h for h in rep["hypotheses"] if "ASM_BGA_HEAD_IN_PILLOW" in h["observation"])
        self.assertIn("返修", hip_hyp["verify"])

    def test_offline_strips_prior_round_echo_and_keeps_measurements_first(self):
        store = EvidenceStore()
        desc = (
            "本轮补测阻值\n\n【历史轮次】\n"
            "待办检查：检查 WLCSP 闪光灯见光死、CAF 导电阳极丝与 EN/NRST/BOOT0"
        )
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": desc})
        store.add({
            "id": "E1", "name": "实测 · 3V3 · 阻值 1.5 Ω", "kind": "measured",
            "verified": True,
            "detail": {"point": "3V3", "metric": "resistance", "value": 1.5,
                       "unit": "Ω", "value_ohm": 1.5, "condition": "断电"},
        })
        box = ToolBox(ir=None, store=store)
        out = offline_report(box, desc, ir=None)
        rep = out["report"]
        # Prior-round history keywords must NOT echo back into knowledge lookup
        obs_all = " ".join(h["observation"] for h in rep["hypotheses"])
        self.assertNotIn("PHY_WLCSP_PHOTOELECTRIC", obs_all)
        self.assertNotIn("FAB_CAF_MIGRATION", obs_all)
        # Verified low-resistance measurement must stay #1 confirmed finding
        self.assertEqual(rep["conclusion_status"], "confirmed")
        self.assertEqual(rep["hypotheses"][0]["status"], "confirmed")

    def test_knowledge_tool_never_grants_confirmed_status(self):
        store = EvidenceStore()
        desc = "AMS1117换陶瓷电容后输出高频自激振荡"
        store.add({"id": "E0", "name": "用户描述", "kind": "text", "detail": desc})
        box = ToolBox(ir=None, store=store)
        fake_confirmed = {
            "summary": "已确认是LDO ESR失配振荡。",
            "conclusion_status": "confirmed",
            "hypotheses": [{
                "category": "设计缺陷", "status": "confirmed", "confidence": "high",
                "location": {"label": "LDO 输出电容"},
                "observation": "知识库匹配 LDO ESR 自激振荡。",
                "evidence": ["E0"], "counter_evidence": "未实测波形。",
                "repair": "串联 1Ω 电阻验证。", "revision": "改用兼容陶瓷电容的 LDO。",
                "verify": "示波器对比串阻前后振荡是否消失。",
            }],
            "checks": [{
                "id": "c1", "instruction": "在输出 MLCC 串 1Ω 电阻测波形。",
                "expected_if_true": "振荡消失。", "expected_if_false": "振荡仍在。",
                "evidence": ["E0"],
            }],
            "out_of_scope_notes": [], "model_trace": {},
        }
        provider = ScriptedProvider([
            {"tool_calls": [{"id": "c1", "name": "lookup_fault_knowledge",
                             "arguments": {"symptom": desc}}]},
            {"text": json.dumps(fake_confirmed, ensure_ascii=False)},
        ])
        out = run_agent(provider, box, desc)
        self.assertEqual(out["trace"][0]["tool"], "lookup_fault_knowledge")
        self.assertTrue(out["trace"][0]["ok"])
        self.assertEqual(out["report"]["conclusion_status"], "hypothesis")
        self.assertEqual(out["report"]["hypotheses"][0]["status"], "hypothesis")
        self.assertTrue(out["report"]["summary"].startswith("【待验证】"))


if __name__ == "__main__":
    unittest.main()
