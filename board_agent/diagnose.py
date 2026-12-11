"""Derive bounded findings and applicable next measurements from evidence."""
import math

from .evidence import TIME_FACTORS


def assess(case, measurements, notes):
    kind = case["kind"]
    tests = []
    findings = []

    def check(label, text, *evidence):
        tests.append({"id": label, "instruction": text, "evidence": list(evidence)})

    def finding(text, *evidence):
        findings.append({"text": text, "evidence": list(evidence)})

    if kind == "uart":
        tx = measurements.get("tx", {})
        baud = tx.get("baud")
        receiver = notes.get("receiver_baud")
        if not baud:
            check("capture_tx", "在 TX 与 GND 间采集含空闲电平及完整 0x55 帧的波形，再核对 8N1。", "pcb")
        else:
            finding(f"发送端位宽 {tx['bit_us']:.2f} µs，约 {baud:.0f} baud，符合已声明的 0x55 帧。", "tx")
        if receiver is None:
            check("read_receiver", "读取电脑端实际波特率、帧格式及所用串口。", "pcb")
        elif type(receiver) is not int or receiver <= 0:
            raise ValueError("receiver_baud 必须是正整数")
        elif baud:
            if abs(baud/receiver-1) > .05:
                finding(f"波形速率与记录的接收设置 {receiver} baud 不匹配。", "tx", "receiver_baud")
                retest = notes.get("retest", {})
                recovered = retest.get("rx_hex", "").split()
                setting = retest.get("receiver_baud")
                if (type(setting) is int and setting > 0 and abs(baud/setting-1) <= .05
                        and retest.get("only_receiver_changed") is True
                        and retest.get("format") == "8N1"
                        and len(recovered) >= 3 and all(b == "55" for b in recovered)):
                    finding("只校正接收参数后，同一测试帧已连续正确接收。案例记录支持波特率失配。", "tx", "receiver_baud", "retest")
                else:
                    check("match_receiver", "将接收端调为与发送固件一致的速率和 8N1，复发同一帧并保存接收字节。", "tx", "receiver_baud")
            else:
                finding(f"发送波形与接收设置 {receiver} baud 相符（筛查容差 5%）。", "tx", "receiver_baud")
                check("check_bytes", "核对接收日志是否连续出现 55，再检查帧格式和接线。", "tx", "receiver_baud")
    elif kind == "enable":
        for key in ("vin", "en", "vout"):
            if key not in measurements:
                check("measure_"+key, f"按工程映射补测 {key.upper()} 对其参考地的稳态电压。", "pcb")
        if all(k in measurements for k in ("vin","en","vout")):
            vin, en, out = (measurements[k]["mean_V"] for k in ("vin","en","vout"))
            bounds = case["limits"]
            if vin < bounds["vin_min_V"]:
                finding("芯片输入未达到案例指定的启动条件，优先排查供电。", "vin", "limits")
            elif en < bounds["en_low_V"] and out < bounds["off_max_V"]:
                finding("VIN 达到设定条件，EN 和输出均低，使能支路是优先排查对象。", "vin","en","vout","limits")
                check("compare_en", "固定输入与负载，恢复使能开关，重测 EN 与 VOUT 并保留两组读数。", "en","vout")
            else:
                finding("现有三个读数不符合案例设定的使能禁用特征。", "vin","en","vout","limits")
            check("compare_output", "对比稳压器输出端与端口输出，检查中间保护器件压降。", "pcb","vout")
    elif kind == "ripple":
        for key in ("baseline","suspect"):
            if key in measurements:
                finding(f"{key} 选窗峰峰值 {measurements[key]['vpp_mV']:.2f} mV。", key)
            else:
                check("capture_"+key, f"在同一输出电容两端补采 {key} 的稳态波形。", "pcb")
        if all(k in measurements for k in ("baseline","suspect")):
            setups = notes.get("setups", {})
            keys = ("load_mA","input_V","probe","bandwidth_MHz","coupling","sample_rate_Hz")
            a,b = (setups.get(k, {}) for k in ("baseline","suspect"))
            def duration(m):
                t0,t1 = m["window"]
                return (t1-t0)*TIME_FACTORS[m["time_unit"]]
            same_window = math.isclose(duration(measurements["baseline"]), duration(measurements["suspect"]))
            if same_window and all(a.get(k) not in (None,"") and a[k]==b.get(k) for k in keys):
                delta = measurements["suspect"]["vpp_mV"] - measurements["baseline"]["vpp_mV"]
                finding(f"在所记录的相同条件下，第二组峰峰值相对基线变化 {delta:+.2f} mV。", "baseline","suspect","setups")
                check("repeat_scope", "保持负载与探头连接，重复采集两组，核对重复性和供电对象允许的纹波。", "baseline","suspect")
            else:
                check("align_setup", "记录并统一输入、负载、探头、带宽、耦合、采样率和选窗长度，再比较峰峰值。", "baseline","suspect")
        check("probe_control", "固定电路状态，做探头接地方式的对照，排查测量引入的尖峰。", "pcb")
    else:
        raise ValueError(f"不支持的场景 {kind}")
    return findings, tests
