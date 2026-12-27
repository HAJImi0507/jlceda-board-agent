"""Read-only demo rounds for the upload desk and CLI. No expected answers enter review()."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]

# Each entry describes only the evidence a user would supply at this stage.
# Stage 1 never includes a repair, a passing trace or the expected diagnosis.
TITLES = {
    "A": "供电使能", "B": "UART 乱码", "C": "输出纹波",
    "D": "I²C 无应答", "E": "串口速率异常",
    "F1": "周期重启 ①", "F2": "周期重启 ②",
    "G": "RS485 丢帧", "H": "跳转后 HardFault", "I": "异常定位到源码",
}
STAGES = {
    "A": [("初测输入与输出", "fault.csv"), ("补测 EN", "en.csv")],
    "B": [("采集发送端波形", "tx.csv"), ("核对接收端设置",), ("单变量复测",)],
    "C": [("对比两组波形", "baseline.csv", "suspect.csv"), ("补齐仪器条件",)],
    "D": [("分析总线波形", "before.csv"),
          ("加入固件与日志", "board.ioc", "sensor.c", "boot.log"),
          ("载入修正后波形", "after.csv")],
    "E": [("联查配置、日志与 TX", "board.ioc", "usart.c", "boot.jsonl", "tx_before.csv"),
          ("载入时钟修正后波形", "tx_after.csv")],
    "F1": [("对照供电与复位", "boot_brownout.log", "nrst_3v3_brownout.csv")],
    "F2": [("对照供电与复位", "wdt_task.c", "boot_wdt.log", "nrst_3v3_wdt_before.csv"),
           ("检查 500 ms 间隔的复测", "nrst_3v3_wdt_after.csv"),
           ("改用 5 ms 间隔重新采集", "nrst_3v3_wdt_dense.csv")],
    "G": [("对照 TX 与方向脚", "rs485.c", "rs485_before.csv"),
          ("载入修正后波形", "rs485_after.csv")],
    "H": [("联查链接地址与异常现场", "STM32F103C8_APP.ld", "system_stm32f1xx.c",
           "app.map", "crash.snapshot.json")],
    "I": [("读取异常寄存器", "fault.snapshot.json"),
          ("加入同一构建的 ELF 和 C 源码", "pulse.elf", "pulse.c")],
}
_RETESTS = {
    "D": ("I2C1", "仅将 HAL_I2C_Master_Transmit 地址改为 EEPROM_ADDR_7BIT << 1"),
    "E": ("RCC", "仅修正 SystemClock_Config PLL 使 SYSCLK=72MHz"),
    "F2": ("RESET", "仅给 Sensor_Poll_Loop 阻塞等待增加 50ms 超时退出"),
    "G": ("RS485", "仅将 RS485 DE 释放移至 HAL_UART_TxCpltCallback"),
}
_PROTOCOLS = {
    "D": ("i2c", "I2C1"), "E": ("uart", "USART1_TX"),
    "F1": ("reset", "NRST"), "F2": ("reset", "NRST"),
    "G": ("rs485", "USART2_RS485"),
}


class MissingExampleError(ValueError):
    def __init__(self):
        super().__init__("当前安装环境未包含内置示例工程，请克隆完整仓库体验示例"
                         "或直接上传您自己的 .epro/.csv 文件。")


def _file(root, name):
    path = (root / name).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        raise MissingExampleError()
    return path


def sample_root(root=ROOT):
    """Use bundled data in a wheel and the project fixtures in a checkout."""
    bundled = root / "board_agent" / "bundled"
    return bundled if (bundled / "examples").is_dir() else root


def load_example(case_id, root=ROOT):
    if case_id not in STAGES:
        raise ValueError("未知样例编号")
    root = sample_root(root)
    folder = _file(root, f"examples/{case_id}/case.json").parent
    case = json.loads((folder / "case.json").read_text(encoding="utf-8-sig"))
    project = None
    if case.get("project"):
        project = _file(root / "参考工程", (folder / case["project"]).resolve())
        if project.suffix.lower() != ".epro":
            raise MissingExampleError()
    return folder, case, project


def guide(case_id, stage):
    if case_id not in STAGES or type(stage) is not int or not 1 <= stage <= len(STAGES[case_id]):
        raise ValueError("未知样例或轮次")
    steps = STAGES[case_id]
    return {"id": case_id, "title": TITLES[case_id], "stage": stage,
            "steps": [item[0] for item in steps]}


def bundle(case_id, stage=1, root=ROOT):
    info = guide(case_id, stage)
    folder, case, project = load_example(case_id, root)
    step, *names = STAGES[case_id][stage-1]
    title = f"案例 {case_id} · {TITLES[case_id]}"
    files, specs, readings = [], {}, []
    paths = [_file(folder, n) for n in names]
    if stage == 1 and project:
        paths.insert(0, project)
    for path in paths:
        files.append({"name": path.name, "data": base64.b64encode(path.read_bytes()).decode("ascii")})
        if path.suffix == ".csv" and case_id in _PROTOCOLS:
            task, point = _PROTOCOLS[case_id]
            specs[path.name] = {"task": task, "point": point}
    description = f"【模拟数据 · {title}】\n" + (case.get("symptom") or case.get("description", ""))
    if stage > 1:
        description = f"【模拟补测 · {title}】{step}。"
    if case_id in ("A", "B", "C"):
        supplement = {}
        if stage > 1:
            filename = "retest.json" if stage == 3 else "followup.json"
            supplement = json.loads(_file(folder, filename).read_text(encoding="utf-8-sig"))
        captures = supplement.get("captures") or case["captures"]
        for key, spec in captures.items():
            point = spec["point"]
            settings = specs.setdefault(spec["file"], {
                "time_unit": spec["time_unit"], "unit": spec["unit"],
                "channel": spec["channel"], "point": point,
                "task": {"A": "dc", "B": "uart", "C": "ripple"}[case_id],
            })
            if settings["channel"] == spec["channel"] and point in case["points"]:
                settings["probe"] = case["points"][point]
            if case_id == "C" and stage == 2:
                settings["setup"] = supplement["notes"]["setups"][key]
        if case_id == "B" and stage == 2:
            readings.append({"kind": "measured", "metric": "uart_config", "point": "RX",
                             "receiver_baud": supplement["notes"]["receiver_baud"]})
        if case_id == "B" and stage == 3:
            retest = supplement["notes"]["retest"]
            readings.append({"kind": "retest", "metric": "uart_rx", "point": "RX",
                             "rx_hex": retest["rx_hex"], "receiver_baud": retest["receiver_baud"],
                             "only_receiver_changed": retest["only_receiver_changed"],
                             "capture_sha256": hashlib.sha256(_file(folder, "tx.csv").read_bytes()).hexdigest()})
    if stage == 1 and case_id in ("F1", "F2"):
        # Explicit synthetic trigger coordinates. Never infer clocks from nearby reset events.
        log = next(p for p in paths if p.suffix == ".log")
        log_ms, wave_ms = (450, 0) if case_id == "F1" else (0, 48)
        specs[paths[-1].name]["sync"] = {
            "log_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
            "log_ms": log_ms, "wave_ms": wave_ms, "max_delay_ms": 80,
        }
        description += f"\n模拟采集的同步标记为日志 {log_ms} ms 对应示波器 {wave_ms} ms，允许启动延迟 80 ms。"
    if case_id in _RETESTS and (stage == len(STAGES[case_id]) or (case_id == "F2" and stage == 2)):
        point, change = _RETESTS[case_id]
        readings.append({"kind": "retest", "metric": "sw_retest", "point": point,
                         "change_summary": change, "only_target_changed": True, "passed": True,
                         "condition": "模拟单变量对照，硬件与接线未改动",
                         "capture_sha256": hashlib.sha256(paths[-1].read_bytes()).hexdigest()})
    result = {"id": case_id, "title": title, "source": "synthetic", "sample": info,
              "description": description, "files": files, "csv_specs": specs,
              "measurements": readings}
    if project and stage == 1:
        result["target_board"] = case["board"]
    return result


def replay(case_id, through=None):
    """Use the actual review pipeline, isolated from user sessions and online providers."""
    from .intake import review
    from .session import SessionStore

    last = len(STAGES[case_id]) if through is None else through
    guide(case_id, last)
    results = []
    with TemporaryDirectory() as tmp:
        store = SessionStore(tmp)
        for stage in range(1, last + 1):
            data = bundle(case_id, stage)
            if results:
                data["session_id"] = results[-1]["session_id"]
            results.append(review({**data, "mode": "offline"}, session_store=store))
    return results
