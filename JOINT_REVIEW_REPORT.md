# Antigravity × Codex 联合审核报告

> **审核对象**：`首板故障反推与软硬物理联合诊断 Agent`（Codex `contest` 工作区：`C:\Users\12426\Desktop\嘉立创热身赛\首板故障反推与软硬物理联合诊断 Agent`）
> **审核方式**：Antigravity (Gemini) 独立全量代码审读 + Codex (`gpt-6.2-astra`, reasoning `high`, 只读模式，会话 `codex:01a262b0-9913-7b02-adb1-7686e74d66b8`) 独立审查与边界实测复现，双方结论逐条回代码交叉核实。
> **审核基准**：用户原始需求（多模态自由输入 + 原理图/PCB 寄生路径 + 波形 + 高清板照 + 固件联合反推漏件/虚焊/设计硬伤/引脚配置错误 + 嘉立创 EDA 插件）与 [立项方案.md](立项方案.md)、嘉立创 EDA AI 生态热身赛（AI Agent 赛道）提交要求。

---

## 一、总评与核心结论

当前仓库已经具备不错的工程雏形（13 项现有单元测试全部通过，`.epro` 三案例离线复算准确，已有一个可打包的 `.eext` 插件原型），但**距离“可直接夺奖的 AI Agent 赛道最终交付品”仍有 5 处结构性硬伤**：

1. **两套系统严重割裂**：CLI / `/examples`（`__main__.py` + `evidence.py` + `diagnose.py`）与首页自由诊断（`intake.py` + `design_review.py` + `inference.py`）完全不互通。评委在首页上传项目自带的 `.epro` 参考工程会直接报错，上传波形 CSV 也享受不到确定性波特率/纹波计算。
2. **本质仍是单次 LLM 调用，并非真正的 Agent**：`model_driver.cjs` 硬编码 `tools: []`，仅把静态截断后的工程摘要一次发给模型。遇到大板截断、需局部放大焊点/波形、需下钻查询网络/固件时，系统无法自主调用工具验证假设。
3. **EDA 解析与硬件证据链路存在高危误判 Bug**：双方核实出多个足以导致**硬件探测短路风险**或**引用已删除走线**的真实代码缺陷。
4. **嘉立创 EDA 插件仅为单向手动传页**：缺少一键整板同步与**诊断结论反向高亮定位**，尚未体现插件的不可替代价值。
5. **模型强绑定与交付仓库不自洽**：网页强耦合本机 `DeepSeek Harness` 私有插件 API 且无离线回退；Git 未跟踪全部网页与插件代码，且 `.gitignore` 忽略了 `/参考工程/`，干净克隆无法复现。

---

## 二、逐条核实的事实出入与缺陷清单

> 标注说明：`[共同核实]` = Antigravity 与 Codex 独立发现并互相印证；`[Codex 发现·AGY 复核]` = Codex 实测挖出、AGY 已回代码核实；`[AGY 发现]` = Antigravity 代码审读发现。

### A. 高风险（上线/演示事故或硬件误导）

| # | 严重项 | 来源 | 核实位置与具体表现 |
|---|---|---|---|
| H1 | **同名位号静默覆盖，可能把地线指成电源输出** | `[Codex 发现·AGY 复核]` | `board_agent/evidence.py:30-31` 用 `(ref, pin)` 作为字典键，后出现覆盖前者。在随附 `TPS54331` 真实 `.epcb` 中，两个器件显示位号同为 `-`（`e228-1` 接 `GND`，`e240-1` 接 `VOUT`）。传入 `["-","1"]` 会静默返回 `VOUT`，存在误导实测短接的风险。 |
| H2 | **旧版本走线、JSON 空串删除线与已删除图页仍进入返修依据** | `[Codex 发现·AGY 复核]` | `board_agent/design_review.py:13-31` 完全忽略记录 `ticket` 顺序；遇到 JSON 空串 `""` 删除记录时因 `body` 非空且非 `dict` 被静默忽略而非删除旧记录；且不处理 `DELETE_DOC`。改版后的工程会出现“对着已删走线出诊断报告”。 |
| H3 | **跨板/跨工程证据静默拼凑** | `[Codex 发现·AGY 复核]` | `board_agent/intake.py:134,170-180` 按全局文件后缀集合判断是否缺 `.esch2`/`.epcb2`，且 `eda_extension/dist/index.js:12-18` 不传 `projectUuid`/`boardName`。甲板的原理图 + 乙板的 PCB 可以合法通过校验并让模型对另一块板的同名 `R7` 给返修建议。 |
| H4 | **模型输出校验过松，伪造位号与未区分结论状态均被放行** | `[Codex 发现·AGY 复核]` | `board_agent/intake.py:213-221` 未校验 `summary` 非空、`len(hypotheses) <= 4`、`category` 合法枚举、`checks` 非空字符串，且协议缺少 `confirmed / hypothesis / ruled_out / out_of_scope` 状态字段。实测仅凭 `E0` 描述 + 编造位号 + 任意类别 + 5 项假设 + 空检查项仍能通过。 |
| H5 | **CLI“禁用工具”仅有提示词软约束** | `[Codex 发现·AGY 复核]` | `board_agent/__main__.py:35-43` 调用普通 `dsh --profile headless -`，仅在 Prompt 里写“不使用任何工具”，未在运行时硬禁用工具。不可信的案例/固件文本直接进入可能具备本机工具权限的会话。 |
| H6 | **当前 Git 仓库不可独立复现** | `[共同核实]` | `git status` 显示网页、插件、驱动与 `test_intake.py` 全部为 untracked；`.gitignore:3` 忽略了 `/参考工程/`，导致干净检出后连 `--offline` 都无法运行 3 个示例。 |

### B. 中风险（核心能力短板与体验硬伤）

| # | 问题域 | 来源 | 核实位置与具体表现 |
|---|---|---|---|
| M1 | **CLI 与网页完全割裂，且首页不支持 `.epro`/`.epro2` 与固件源码** | `[共同核实]` | `intake.py:18` 仅允许 `.eprj3/.esch2/.epcb2`，项目自带的 `.epro` 无法上传；`.ioc/.c/.h` 固件文件不在白名单内；首页 `intake.wave()`（`intake.py:90-122`）仅算极值/变化次数，既不检查单位也不复用 `evidence.capture()` 的 UART 估算。 |
| M2 | **原理图引脚映射漏掉所有旋转/镜像器件与非端点连接** | `[共同核实]` | `design_review.py:87-93` 硬限制 `not item.get("isMirror") and item.get("rotation",0)==0`，且仅用坐标精确相等匹配具名导线端点，未处理旋转/镜像坐标变换、容差、T 型节点、网标/跨页连接，未解出引脚直接消失而不标注 `unresolved`。 |
| M3 | **PCB 寄生路径分析过浅且存在 V3/V4 单位混用风险** | `[共同核实]` | `design_review.py:101-122` 仅累计直线长度（忽略分支拓扑、圆弧、铺铜/参考平面连续性、开关回路面积与去耦电容邻近度）；地孔仅匹配 4 个固定网名（漏 `VSS`/`GND_POWER` 等）；且一律标为 `mil`，未判别 V3/V4 单位差异。 |
| M4 | **ZIP 静默丢弃非设计文件** | `[Codex 发现·AGY 复核]` | `intake.py:57-68` 解压 ZIP 时仅保留 `DESIGN` 后缀，包内的 CSV、板照、固件 TXT 被静默丢弃而不报错。 |
| M5 | **多轮会话状态退化、同名覆盖与复测未绑定版本** | `[共同核实]` | `intake.js:41-47,120-122` 用文件名作 Map 键（同名板照/CSV 直接覆盖，无法前后对照），每轮重传全量 Base64 且拼接历史纯文本易撞 12000 字上限，刷新页面记录全失；CLI 补测合并未将 `retest` 绑定到特定 TX 捕获哈希，替换 TX 后旧复测仍有效。 |
| M6 | **插件配对“先删后回”丢包 + 大小限制不一致 + 无反向高亮** | `[共同核实]` | `eda_pair.py:30` 先 `pop` 文档再发送 HTTP 响应，网络抖动即永久丢页；`web.py:145` 给 `/api/eda/send` 设 16 MiB 上限低于网页 48 MiB 承诺；每次只能手动粘贴连接码传单页，且缺少从诊断报告反向在 EDA 中选中高亮位号/网络的能力。 |
| M7 | **并发锁阻塞、无流式进度与多 PDF 页码冲突** | `[共同核实]` | `web.py:141-146` 在读取请求体前即占全局 `RUN_LOCK` 且无读超时，上传卡顿会让所有分析请求 409；长达 170s 的等待无 SSE 进度流；`intake.py:159-160` 用全局 `pages` 套用全部 PDF，多 PDF 页数不同会直接报错。 |
| M8 | **模型后端强绑定 DSH 且报告未留痕模型版本** | `[共同核实]` | `inference.py:11` 漏了 `C:/dsh/resources/runtime/cli/bin/dsh.cmd` 回退；`web.py:65` 硬编码 `offline=False`；强耦合 DSH 私有插件 API 导致评委难以在其他环境复现；报告只记 `DeepSeek Harness headless`，未记录具体 `provider/model/version`。 |

### C. 低风险（细节修正）

- **L1（中文截断告警误报）** `[Codex 发现·AGY 复核]`：`intake.py:185-186` 按字符截断 12000，却按 UTF-8 字节数 `len(raw) > 12000` 触发告警；且未兼容 Windows 常见 GBK/GB18030 串口日志编码 `[AGY 发现]`。
- **L2（客户端版本与依赖锁定）** `[Codex 发现·AGY 复核]`：`extension.json` 声明 `engines.eda >= 4.1.0`，而本机可核实的安装包存在 `3.2.121`；`requirements-web.txt` 版本区间过宽，建议在文档中记录已验证环境快照。
- **L3（测试缺真实负例）** `[共同核实]`：现有 13 个测试未覆盖双位号歧义、JSON 空串/`DELETE_DOC` 删除、旋转镜像引脚、跨板串扰、ZIP 混装、非法模型 JSON 拦截、替换测量后复测失效等关键失败模式。

---

## 三、后续行动

基于上述共同审核结论，已编制完整的最终版开发规格书 [WORKBUDDY_BUILD_SPEC.md](WORKBUDDY_BUILD_SPEC.md)，可直接交由 **WorkBuddy** 按 P0 → P1 → P2 顺序完成最终参赛 Agent 的开发、集成与全量验收测试。
