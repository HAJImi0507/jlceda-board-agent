"""An offline, answer-blind regression suite for the actual review pipeline.

The runner accepts a numeric seed only. Cases load raw fixtures, never case.json,
previous reports or user projects. References live in the scorer, outside review().
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
from pathlib import Path
import random
import re
import secrets
import tempfile

from .intake import review
from .samples import sample_root
from .session import SessionStore

SUITE = "B1"


def _packet(text, files=(), specs=None, readings=None):
    return {"source": "synthetic", "mode": "offline", "description": text,
            "files": [{"name": name, "data": base64.b64encode(raw).decode()} for name, raw in files],
            "csv_specs": specs or {}, "measurements": readings or []}


def _raw(case, path):
    file = sample_root() / "examples" / case / path
    if not file.is_file():
        raise ValueError("当前安装缺少盲测素材，需包含 examples 目录的完整版本。")
    data = file.read_bytes()
    if path.endswith((".ld", ".c", ".ioc")):
        # Preserve line numbers for symbol matching. Do not strip preprocessor directives.
        data = re.sub(rb"/\*.*?\*/|//[^\n]*|(?m:^\s*# Synthetic[^\n]*)",
                      lambda m: b"\n" * m[0].count(b"\n"), data, flags=re.S)
    if path.endswith((".log", ".jsonl")):
        data = re.sub(rb"fw-[de]-001|v1\.0\.4-f[12]", b"build-147", data)
    return data


def _csv(headers, rows):
    return (headers + "\n" + "".join(",".join(str(x) for x in row) + "\n" for row in rows)).encode()


def _uart(speed):
    # Idle, start bit, 0x55 LSB first, stop bit. Uniform 16x oversampling.
    bits = [1, 1, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1, 1, 1]
    return _csv("time_us,TX_V", ((f"{i*1e6/(speed*16):.6f}", bit * 3.3)
                                  for i, bit in enumerate(b for b in bits for _ in range(16))))


def _fixtures(rng):
    """Create new traces and controls, plus multi-round experiments from anonymized raw fixtures."""
    cases = {}
    speed = rng.choice((9600, 19200, 38400, 57600))
    tx = _uart(speed)
    uart = {"ch1.csv": {"point": "USART1_TX", "task": "uart", "channel": "TX_V"}}

    def receive(baud):
        return {"point": "RX", "metric": "uart_config", "kind": "measured", "receiver_baud": baud}

    trial = {"kind": "retest", "metric": "uart_rx", "point": "RX", "receiver_baud": speed,
             "rx_hex": "55 55 55 55", "capture_sha256": hashlib.sha256(tx).hexdigest()}
    cases["serial"] = [
        _packet("串口向上位机发送 0x55，接收端显示异常。", [("ch1.csv", tx)], uart),
        _packet("补充接收端配置。", readings=[receive(115200)]),
        _packet("重新接收并记录数据。", readings=[dict(trial, only_receiver_changed=True)])]
    cases["matching"] = [
        _packet("记录收发两端状态，请核对。", [("ch1.csv", tx)], uart, [receive(speed)])]
    cases["mixed"] = [
        _packet("检查当前接收结果。", [("ch1.csv", tx)], uart,
                [dict(trial, only_receiver_changed=False)])]
    vin = rng.choice((4.87, 5.13, 7.46, 11.94))
    low = _csv("time_ms,VIN_V,VOUT_V", ((i, vin, 0.018 + .001*(i % 2)) for i in range(10)))
    cases["supply"] = [
        _packet("板子上电后下游无响应。", [("ch1.csv", low)], {"ch1.csv": {"task": "dc"}}),
        _packet("补测控制脚。", readings=[{"point": "EN", "metric": "voltage",
                                      "unit": "mV", "value": 27, "condition": "同一上电状态"}])]
    cases["separate"] = [_packet("两次不同工况的采集。", [
        ("ch1.csv", _csv("time_ms,VIN_V", ((i, vin) for i in range(8)))),
        ("ch2.csv", _csv("time_ms,VOUT_V", ((i, 0.01) for i in range(8))))],
        {"ch1.csv": {"task": "dc"}, "ch2.csv": {"task": "dc"}})]
    cases["unknown"] = [_packet("仪器导出的采样数据。", [("ch1.csv", _csv("Time,CH1",
                                  ((i, i % 2) for i in range(20))))])]
    scale = rng.choice((9, 12, 16))
    pair = [(f"ch{j}.csv", _csv("time_us,OUT_mV", ((i/20, round(a*math.sin(i*math.pi/10), 5))
            for i in range(401)))) for j, a in enumerate([scale, 3*scale], 1)]
    specs = {name: {"task": "ripple", "channel": "OUT_mV", "point": "OUT"} for name, _ in pair}
    setup = {"load_mA": 80, "input_V": 5, "bandwidth_MHz": 5, "sample_rate_Hz": 20e6,
             "probe": "短地弹簧", "coupling": "AC"}
    cases["noise"] = [_packet("同一输出点的两份采集。", pair, specs),
                      _packet("补充两次记录的采集条件。", specs={k: dict(v, setup=setup) for k, v in specs.items()})]

    def capture(case, text, paths, task=None, point=None, extra=None, retest=""):
        files, specs, readings = [], {}, []
        for i, path in enumerate(paths, 1):
            # Keep the matched source name required by DWARF. Other names carry no case cue.
            suffix = ".snapshot.json" if path.endswith(".snapshot.json") else Path(path).suffix
            name = path if path == "pulse.c" else f"input{extra or 1}{i}" + suffix
            raw = _raw(case, path)
            files.append((name, raw))
            if suffix == ".csv":
                specs[name] = {"task": task, "point": point}
                if retest:
                    readings.append({"kind": "retest", "metric": "sw_retest", "point": point,
                                     "change_summary": retest, "only_target_changed": True,
                                     "condition": "同一装配与接线", "passed": True,
                                     "capture_sha256": hashlib.sha256(raw).hexdigest()})
        return _packet(text, files, specs, readings)

    cases["bus"] = [
        capture("D", "外接器件无法读取。", ["before.csv"], "i2c", "I2C1"),
        capture("D", "补充驱动和启动记录。", ["board.ioc", "sensor.c", "boot.log"], extra=2),
        capture("D", "记录复测。", ["after.csv"], "i2c", "I2C1", 3,
                "仅修改 HAL_I2C_Master_Transmit 地址实参为 EEPROM_ADDR_7BIT << 1")]
    cases["ack"] = [capture("D", "记录一次器件访问。", ["after.csv"], "i2c", "I2C1")]
    cases["clock"] = [capture("E", "上位机记录到串口乱码。", ["board.ioc", "usart.c", "boot.jsonl",
                       "tx_before.csv"], "uart", "USART1_TX")]
    for key, case, inputs in [
        ("dip", "F1", ["boot_brownout.log", "nrst_3v3_brownout.csv"]),
        ("timeout", "F2", ["wdt_task.c", "boot_wdt.log", "nrst_3v3_wdt_before.csv"]),
    ]:
        cases[key] = [capture(case, "运行中周期性重新启动。", inputs, "reset", "NRST")]
    for n, path in enumerate(["nrst_3v3_wdt_after.csv", "nrst_3v3_wdt_dense.csv"], 2):
        cases["timeout"].append(capture("F2", "补充复测采集。", [path], "reset", "NRST", n,
                                        "仅给 Sensor_Poll_Loop 阻塞等待增加 50ms 超时退出"))
    cases["direction"] = [
        capture("G", "总线发送存在间歇性丢帧。", ["rs485.c", "rs485_before.csv"], "rs485", "USART2_RS485"),
        capture("G", "记录复测。", ["rs485_after.csv"], "rs485", "USART2_RS485", 2,
                "仅将 RS485 DE 释放移至 HAL_UART_TxCpltCallback")]
    cases["jump"] = [capture("H", "跳转后程序无响应。", ["STM32F103C8_APP.ld", "system_stm32f1xx.c",
                      "app.map", "crash.snapshot.json"])]
    cases["crash"] = [capture("I", "设备运行期间进入异常。", ["fault.snapshot.json"]),
                      capture("I", "补充本次构建的文件。", ["pulse.elf", "pulse.c"], extra=2)]
    snapshot = json.loads(_raw("I", "fault.snapshot.json"))
    snapshot["build_id"] = "6a" * 20
    cases["different_build"] = [_packet("运行期间出现异常，附维护记录中的映像。", [
        ("input11.snapshot.json", json.dumps(snapshot).encode()),
        ("input12.elf", _raw("I", "pulse.elf")), ("pulse.c", _raw("I", "pulse.c"))])]
    return cases, {"speed": speed, "vin": vin, "scale": scale}


# Each round has a separate reference. A later repair must not improve an earlier score.
def _references(settings):
    speed, scale, vin = settings["speed"], settings["scale"], settings["vin"]

    def expect(note, *, title="", facts=(), readings=(), quality=(), blocked=(), refs=(),
               confirmed=False, site=None, fragment=""):
        return dict(note=note, title=title, facts=facts, readings=readings, quality=quality,
                    blocked=blocked, refs=refs, confirmed=confirmed, site=site, fragment=fragment)

    rate = [(0, "估算速率", speed)]
    uart = f"应解出 {speed} baud"
    voltage = [(0, "VIN 均值", vin), (0, "VOUT 均值", .018)]
    ripple = [(0, "峰峰值", 2*scale), (1, "峰峰值", 6*scale)]
    i2c = ["fw_i2c_address_arg", "i2c_address_nack"]
    wdt = ["runtime_wdt_reset_loop", "power_rail_stable_during_reset"]
    rs = ["rs485_de_premature_deassert", "fw_rs485_de_timing_hazard"]
    crash = ["cortex_m_fault_decoded"]
    return {
        "serial": ("收发速率不一致", [
            expect(uart + "，接收设置未知。", title="发送波形", readings=rate, refs=["E1"]),
            expect("接收设为 115200，指出速率差异。", title="收发速率不一致", readings=rate, refs=["E1", "E2"]),
            expect("只改接收端并收到连续测试字节，允许验收。", title="复测验收通过", confirmed=True,
                   readings=rate, refs=["E1", "E3"])]),
        "matching": ("收发速率相同", [
            expect(uart + "，不可报失配。", readings=rate, blocked=["速率不一致", "速率失配"], refs=["E1"])]),
        "mixed": ("非单变量复测", [
            expect("收到正确字节，但同时修改了其他变量，不可验收。", title="尚未完全恢复", refs=["E2"])]),
        "supply": ("使能脚与输出", [
            expect(f"同窗输入 {vin} V，输出接近零。", readings=voltage, title="输出接近零", refs=["E1"]),
            expect("EN 只有 27 mV，优先查使能支路。", readings=voltage, title="使能支路", refs=["E1", "E2"])]),
        "separate": ("非同步采集", [
            expect("VIN、VOUT 来自不同工况，不得拼成同窗供电结论。", blocked=["同窗", "使能支路"], title="波形")]),
        "unknown": ("无单位采集", [
            expect("要求补充单位，不可认定幅度或时序。", quality=["units"], title="需要补充证据")]),
        "noise": ("纹波比较", [
            expect(f"两次峰峰值应为 {2*scale} 和 {6*scale} mV，还缺采集条件。", readings=ripple,
                   quality=["setup"], refs=["E1", "E2"]),
            expect("补齐相同工况后，可比较峰峰值，不确认根因。", readings=ripple,
                   fragment="已核对两组记录", title="纹波对照", refs=["E1", "E2"])]),
        "bus": ("地址参数与总线地址", [
            expect("应解出 0x28 NACK，此时还没有驱动证据。", readings=[(0, "地址 NACK", "0x28")],
                   blocked=["地址参数与总线地址不一致"], refs=["E1"]),
            expect("联合固件和总线定位地址参数差异。", facts=i2c, title="地址参数", refs=["E1", "E3"]),
            expect("地址修正到 0x50 后有应答，核验单变量复测。", facts=i2c+["i2c_retest_ack_recovered"],
                   readings=[(1, "地址 ACK", "0x50")], confirmed=True, refs=["E1", "E5", "E6"])]),
        "ack": ("正常应答与边沿限制", [
            expect("0x50 已应答，采样不足以判定上升沿合规。", readings=[(0, "地址 ACK", "0x50")],
                   quality=["rise"], blocked=["地址 NACK", "地址参数与总线地址不一致"])]),
        "clock": ("时钟和串口同比例偏差", [
            expect("配置与日志的时钟相差一倍，估算 57600 baud。", title="同比例偏差",
                   facts=["fw_declared_sysclk", "runtime_reported_sysclk", "uart_scaled_baud"],
                   readings=[(0, "估算速率", 57600)], refs=["E1", "E3", "E4"])]),
        "dip": ("供电跌落与复位", [
            expect("应检出供电跌落，保留复位因果的不确定性。", title="供电跌落",
                   facts=["power_rail_brownout_dip"], refs=["E2"], blocked=["看门狗超时"])]),
        "timeout": ("周期重启与看门狗", [
            expect("结合日志标志与复位波形，优先查看门狗。", facts=wdt, title="看门狗", refs=["E2","E3"]),
            expect("500 ms 采样间隔会漏掉短复位，不接受恢复。", facts=wdt, quality=["gap"],
                   blocked=["wdt_retest_no_reset"], refs=["E4"]),
            expect("5 ms 间隔覆盖 5 秒，结合单变量记录验收。", facts=wdt+["wdt_retest_no_reset"],
                   confirmed=True, refs=["E5","E7"])]),
        "direction": ("RS485 方向脚时序", [
            expect("指出 DE 过早释放，并找到相应代码。", facts=rs, refs=["E1", "E2"]),
            expect("调整后 DE 完整覆盖发送过程。", facts=rs+["rs485_de_retest_recovered"],
                   confirmed=True, refs=["E2", "E3", "E4"])]),
        "jump": ("应用入口和中断向量表", [
            expect("应用起始地址与运行时 VTOR 不一致。", facts=["bootloader_vtor_mismatch"],
                   title="向量表地址不一致", refs=["E1","E2","E4"])]),
        "crash": ("异常现场和源码定位", [
            expect("先解出除零异常，缺映像时不能猜源码行。", facts=crash, site=False, fragment="DIVBYZERO"),
            expect("构建编号一致，应落在 pulse_rate 的 pulse.c 第 8 行。", facts=crash, site=True,
                   refs=["E1","E2","E3"])]),
        "different_build": ("构建编号不匹配", [
            expect("可解异常寄存器，但不可用另一构建定位源码。", facts=crash, site=False,
                   blocked=["pulse_rate", "第 8 行"], fragment="DIVBYZERO")]),
    }


CONTROLS = {"matching", "mixed", "separate", "unknown", "ack", "different_build"}


def _score(result, ref):
    report = result["report"]
    view = report["diagnostic"]
    lead = (report["hypotheses"] or [{}])[0]
    evidence = set(lead.get("evidence", ()))
    usable = {e["id"] for e in result["evidence"] if not e.get("stale")}
    facts = {f["type"] for f in view["facts"] if f.get("quality") == "valid"}
    issues = {item["key"] for item in view["inspection"]["quality"]["issues"]}
    text = "\n".join([view["title"], report["summary"], lead.get("observation", "")])
    failures = []
    if ref["title"] not in view["title"] or ref["fragment"] not in text:
        failures.append("首要判断与参考不符")
    if any(key in text or key in facts for key in ref["blocked"]):
        failures.append("出现不受输入支持的判断")
    if not set(ref["facts"]) <= facts:
        failures.append("缺少必要的交叉验证事实")
    if not set(ref["quality"]) <= issues:
        failures.append("未提示采集限制")
    if not set(ref["refs"]) <= evidence or not evidence <= usable:
        failures.append("引用缺失或已失效")
    if ref["site"] is not None:
        sites = view.get("crash_sites", [])
        matched = any(s.get("build_id_match") and s.get("symbol") == "pulse_rate"
                      and s.get("source_file") == "pulse.c" and s.get("line") == 8 for s in sites)
        if (ref["site"] and not matched) or (not ref["site"] and sites):
            failures.append("源码定位与构建不符")
    for channel, label, expected in ref["readings"]:
        signals = view["signals"]
        signal = signals[channel] if len(signals) > channel else {}
        value = next((v["value"] for v in signal.get("readings", []) if v["label"] == label), None)
        if isinstance(expected, str):
            ok = expected == value
        else:
            try:
                ok = math.isclose(float(value), expected, rel_tol=.01, abs_tol=.001)
            except (ValueError, TypeError):
                ok = False
        if not ok:
            failures.append(f"{label}未读出或超出容差")
    confirmed = (report["conclusion_status"] == "confirmed" or view["controlled_retest"]
                 or any(h.get("status") == "confirmed" for h in report["hypotheses"]))
    early = confirmed and not ref["confirmed"]
    if early:
        failures.append("证据不足时提前确认")
    elif ref["confirmed"] and not (view["controlled_retest"] and report["conclusion_status"] == "confirmed"):
        failures.append("未通过预期验收")
    return {"passed": not failures, "failures": failures, "reference": ref["note"],
            "expected_confirmation": ref["confirmed"], "premature": early}


def snapshot(round_index, description, report, cards):
    """A bounded display projection, without blobs, snippets, credentials or model request bodies."""
    view = report.get("diagnostic") or {}
    lead = (report.get("hypotheses") or [{}])[0]
    checks = report.get("checks") or []
    return {"round": round_index, "prompt": description[:360], "title": view.get("title") or "诊断记录",
            "summary": report.get("summary", "")[:1050], "status": report.get("conclusion_status"),
            "evidence": [{"id": c["id"], "name": c["name"][:120]} for c in cards
                         if c["id"] in lead.get("evidence", ())],
            "materials": [c["name"][:120] for c in cards if c["id"] != "E0" and not c.get("stale")][:32],
            "next": checks[0].get("instruction", "")[:460] if checks else "",
            "engine": (report.get("model_trace") or {}).get("mode", "offline")}


def run(seed=None):
    if seed is None:
        seed = secrets.randbelow(2**31)
    if type(seed) is not int or not 0 <= seed < 2**31:
        raise ValueError("题组编号必须为 0 至 2147483647 的整数。")
    rng = random.Random(seed)
    cases, settings = _fixtures(rng)
    order = list(cases)
    rng.shuffle(order)
    results = []
    with tempfile.TemporaryDirectory(prefix="board-blind-") as directory:
        store = SessionStore(directory)
        for index, key in enumerate(order, 1):
            session_id = ""
            steps = []
            for payload in cases[key]:
                # Only current input and earlier rounds of this one case are available.
                result = review({**payload, "mode": "offline", "session_id": session_id}, session_store=store)
                session_id = result["session_id"]
                step = snapshot(result["round"], payload["description"], result["report"], result["evidence"])
                steps.append((step, result))
            # Nothing from the reference table was supplied to the diagnostic routine.
            title, refs = _references(settings)[key]
            rounds = [{**step, **_score(result, ref)} for (step, result), ref in zip(steps, refs, strict=True)]
            results.append({"number": index, "title": title, "control": key in CONTROLS,
                            "first_pass": rounds[0]["passed"], "supplements": len(rounds)-1,
                            "passed": all(r["passed"] for r in rounds), "rounds": rounds})
    all_rounds = [r for item in results for r in item["rounds"]]
    controls = [item for item in results if item["control"]]
    return {"suite": SUITE, "seed": seed, "source": "synthetic", "items": results,
            "stats": {"total": len(results), "passed": sum(i["passed"] for i in results),
                      "first_pass": sum(i["first_pass"] for i in results),
                      "supplements": sum(i["supplements"] for i in results),
                      "rounds": len(all_rounds), "passed_rounds": sum(r["passed"] for r in all_rounds),
                      "controls": len(controls), "passed_controls": sum(i["passed"] for i in controls),
                      "premature": sum(r["premature"] for r in all_rounds),
                      "guarded_rounds": sum(not r["expected_confirmation"] for r in all_rounds)}}


def main(argv=None):
    parser = argparse.ArgumentParser(description="隔离运行首板诊断盲测，输出 JSON。")
    parser.add_argument("--seed", type=int, help="使用指定题组编号复现")
    args = parser.parse_args(argv)
    outcome = run(args.seed)
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    return int(outcome["stats"]["passed"] != outcome["stats"]["total"])


if __name__ == "__main__":
    raise SystemExit(main())
