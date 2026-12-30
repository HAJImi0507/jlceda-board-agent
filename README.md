# 首板故障反推与软硬物理联合诊断 Agent（Board Agent）

[![Release](https://img.shields.io/badge/Release-v2.9.0-4be3b5?style=flat-square)](https://github.com/HAJImi0507/jlceda-board-agent/releases/tag/v2.9.0)
[![Tests](https://img.shields.io/badge/Tests-416%20Passing-2ea44f?style=flat-square)](#验收对照表对照立项目标)
[![JLCEDA](https://img.shields.io/badge/JLCEDA%20Pro-%3E%3D4.1.0-1f6feb?style=flat-square)](#接入嘉立创-eda)
[![Offline](https://img.shields.io/badge/Mode-纯本地离线可用-blueviolet?style=flat-square)](#模型接入与兼容性验证记录)
[![License](https://img.shields.io/badge/License-MIT-blue?style=flat-square)](LICENSE)

> **#嘉立创EDA AI生态热身赛** · AI Agent 赛道参赛项目（Codex × Gemini 联合打磨）
>
> **[⬇ 下载 Windows 便携版 & EDA 插件（v2.9.0）](https://github.com/HAJImi0507/jlceda-board-agent/releases/tag/v2.9.0)** ｜ **[▶ B站演示视频](https://www.bilibili.com/video/BV1SgUSzbEu2/)** ｜ **[📖 用户与评委操作手册](docs/USER_GUIDE.md)** ｜ **[立项方案](docs/立项方案.md)**

**大家都在用 AI 画 PCB，那板子打回来上电不工作、串口乱码、莫名重启怎么办？**  
把 **嘉立创 EDA 工程** + **示波器/逻辑分析仪原生 CSV** + **固件源码 / `.elf` / 崩溃快照** 丢进 Board Agent，它会按证据逐轮排查、拒绝无依据瞎确诊，并支持**直连嘉立创 EDA 客户端一键反向高亮定位到原理图 / PCB 具体器件**。

<p align="center">
  <img src="docs/images/eda-highlight-demo.gif" alt="直连嘉立创 EDA 专业版双向高亮原理图与 PCB 实机演示" width="760" />
  <br />
  <sub>实机直连嘉立创 EDA 专业版 V4.1.123：全板同步 → 原理图 750% 定位 U3 → PCB 1600% 高亮 U3 → 跨元件锁定 Q2</sub>
</p>

### ⚡ 30 秒开箱体验（免配 Python / 免 API Key）

1. **下载解压**：前往 [Releases v2.9.0](https://github.com/HAJImi0507/jlceda-board-agent/releases/tag/v2.9.0) 下载 `BoardAgent-v2.9.0-win64.zip` 完整解压（保留同级 `_internal` 目录），双击 **`BoardAgent.exe`** 即可自动打开本地诊断台；或克隆源码双击 [启动诊断台.bat](启动诊断台.bat)。
2. **体验内置 10 大案例**：点左侧「案例库」，推荐先试 **F2 · 看门狗复测打假**、**I · 崩溃地址穿透 ELF 定位源码第 8 行** 或 **D · I²C 无应答**（默认纯本地离线复算，保密图纸不外传）。
3. **直连嘉立创 EDA**：在嘉立创 EDA 专业版打开工程后，在输入框点「连接 EDA → 同步当前板」，分析完成即可点「在嘉立创 EDA 中定位高亮」。

### 📸 界面与核心能力一览

| 现代 AI 项目工作台（明暗双主题 + 多项目侧栏） |
| :---: |
| ![Board Agent 明暗双主题工作台](docs/images/workbench-dual-theme.png) |

| 防幻觉采样密度拒判（案例 F2：500 ms 驳回 → 5 ms 通过） | 仅凭死机地址穿透 ELF 追到源码第 8 行（案例 I） |
| :---: | :---: |
| ![案例 F2 采样过疏拒判与高密复测通过对比](docs/images/case-f2-retest-contrast.png) | ![案例 I PC=0x0800401A 穿透 ELF 定位 pulse.c 第 8 行](docs/images/case-i-elf-source.png) |

---

## 技术架构与支持范围

直接把 **嘉立创 EDA 专业版工程（`.epro`/`.epro2`/`.eprj3`/`.esch2`/`.epcb2`）** + **主流示波器/逻辑分析仪原生 CSV（Rigol / Siglent / Tektronix / Keysight / Saleae / PulseView）** + **板照 / 多平台固件与链接脚本（STM32 HAL/LL / ESP32 ESP-IDF / Arduino / Zephyr `.ioc/.c/.h/.ino/.ld/.dts/.conf`） / 运行日志与崩溃转储（`.log/.jsonl/.crash/.dump/.snapshot.json/.map/.elf/.axf`）** 拖进 Board Agent，它会自主调用 **9 个严格只读的确定性软硬联合工具与 92 类故障知识库** 反推漏件、虚焊、上升时间过慢、引脚/时钟/地址移位、看门狗 vs 欠压、HardFault/ESP32 RISC-V Panic/RTOS 栈溢出、ESP32 Strapping 脚冲突、Bootloader VTOR 偏移与 CAN/RS485/USB 软硬错配，给出带 SHA-256 证据索引、严格区分「已验证结论 / 待验证假设 / 已排除 / 超出范围」的报告，并支持一键**反向高亮定位回嘉立创 EDA**。内置 10 个可离线复算的模拟验证案例（A/B/C/D/E/F1/F2/G/H/I，共 21 轮），无需 API Key 即可开箱体验。

一核四端：CLI、`/examples` 示例页、首页自由上传与标准 **MCP Server**（`python -X utf8 -m board_agent.mcp_server`）共用同一个解析内核（`eda_parser`）和同一个确定性波形/工程工具箱（`evidence` / `tools`）。
CLI 与 `/examples` 按 `case.json` 的测点映射运行 `diagnose.assess()` 规则验收；首页是自由多模态输入，不读取 `case.json`，经 `report.validate()` 硬校验，物理测点由用户描述或 Agent 工具核对。

## 本地版 2.9.0 快速体验

[证据体检与盲测回放](docs/证据体检与盲测回放-2.9.md) · 在输入框旁点「体检」核对采样条件和读数。在线分析前可以限制模型可读的资料，部分授权时会保留完整的本机主结论。左侧「盲测与回放」可运行 16 个模拟场景、26 轮回归，也可按历史轮次核对原件后离线复算。

模拟盲测可以用题组编号复现。它检查软件的确定性行为，不能用来推算实板诊断命中率。

[首板实测与返修指南](docs/首板实测与返修-2.8.md) · 点「引导排查」逐步回填实测，在「证据 → 返修」管理每块样板的改动，从左侧「波形对比」查看两次采集。三项操作都可离线体验。

**项目工作台**　左侧按项目整理诊断，`Ctrl+K` 搜索，`Ctrl+I` 新建。中间写现象，`Enter` 发送，`Shift+Enter` 换行。右上角「证据」打开波形、附件与实测面板。点太阳或月亮切换主题。参见[工作台指南](docs/项目工作台-2.7.md)。

**此前验证的联调路径**　用嘉立创 EDA 专业版打开工程，在输入框点「连接 EDA」读取当前板，再选择「本机 CLI 已配置的模型」并测试连接。选择在线模式会将文字证据发送到配置的模型服务。参见[客户端与模型联调记录](docs/客户端与模型联调-2.6.md)。

**Windows 便携版**　完整解压后双击 `BoardAgent.exe`，保留同级的 `_internal` 目录。无需安装 Python 或配置模型密钥。[便携版使用说明](docs/便携版使用说明.md) 包含历史目录、离线选项和故障排查。源码目录可通过 `python -X utf8 scripts/build_windows.py .\dist\BoardAgent` 构建便携包。

**源码启动**　双击 [启动诊断台.bat](启动诊断台.bat)，在「案例库」选择 **D · I²C 无应答**。保留离线演示选项，点发送箭头，再按提示分两次加载材料并分析。第 1 轮看总线上的 0x28 NACK，第 2 轮定位到固件地址参数，第 3 轮检查复测波形中 0x50 ACK。点击「导出全部 3 轮」可保存完整历程。

案例库 10 个模拟案例共 21 轮。A 排查输入、使能和输出，B 验证串口收发速率，C 核对纹波对照条件，D 排查 I²C 地址，E 检查系统时钟，F1 与 F2 比较供电跌落和看门狗重启，G 复核 RS485 方向时序，H 用链接映射定位函数，I 用调试映像定位到源码行。模拟数据用于验证诊断流程，不代表真实硬件测试。

[2.5 软件诊断指南](docs/软件联合诊断-2.5.md) 介绍如何选取固件工程文件、用 PC 和调试映像查到源码、对齐启动日志与复位波形，以及为什么采样过疏的复测无法通过。

从本项目源码目录也可离线复算。下列命令分别运行初诊、完整复测和结构化导出。

```powershell
python -X utf8 -m board_agent --demo D --through 1
python -X utf8 -m board_agent --demo D
python -X utf8 -m board_agent --demo H --json --out H-report.json
```

实板排查请先点「新建诊断」，核对目标板号、采样单位、测点和工况。通过「回填实测」记录测量。受控复测必须绑定对应的波形，后续同测点复测会替代旧验收记录。离线模式不调用外部模型。启用在线后端时，模型可读取描述、证据目录、工具结果和随附图像。仅内存选项限制新增软件原件落盘，分析报告仍会保留。

## 打开网页诊断台

在包含本 README 的目录打开 PowerShell（完整图片/PDF 解析需安装 `requirements-web.txt`；仅做 EDA 工程 + 示波器 CSV 离线诊断可纯标准库零依赖直接启动）：

```powershell
python -m pip install -r requirements-web.txt
python -X utf8 -m board_agent.web
```

也可通过标准 Python 包安装命令行入口（`board-agent`、`board-agent-web`、`board-agent-mcp`）：

```powershell
python -m pip install ".[web]"   # 完整 Web（含图片/PDF 解析）；纯核心零依赖：python -m pip install .
board-agent-web --open           # 启动工作台并自动打开浏览器
board-agent-mcp --root .         # 启动零依赖 MCP Server（图片 ROI 裁剪需 Pillow）
```

> 若已安装 `uv`，也可直接一行拉起工作台：
> `uvx --with "Pillow>=10,<14" --with "PyMuPDF>=1.24.3,<3" --from git+https://github.com/HAJImi0507/jlceda-board-agent.git board-agent-web --open`
> 本地构建的 2.9.0 Wheel 包含十个案例及两份参考工程。历史版本资源可能不同。

打开 [联合诊断台](http://127.0.0.1:8765/) 描述故障，可附板照、示波器或逻辑分析仪截图、PDF、TXT、波形 CSV、多平台固件与链接脚本（`.ioc`/`.c`/`.h`/`.cpp`/`.hpp`/`.ino`/`.ld`/`.dts`/`.dtsi`/`.conf`/`.ini`）、运行日志/崩溃转储/符号表（`.log`/`.jsonl`/`.crash`/`.dump`/`.snapshot.json`/`.map`/`.elf`/`.axf`，可选择仅在内存中读取原文件，提取结果仍会保存），以及嘉立创 EDA 的工程文件、工程文件夹或 ZIP。附件解包后合计上限 48 MiB、160 个文件；每轮最多 16 张图片或 PDF 页。

- CSV 首列为递增时间，列名带单位（如 `time_us`、`out_mV`），并自动兼容 **Rigol（含 `Sequence/Start/Increment` 时间重建）、Siglent、Tektronix（含 5 列并排导出）、Keysight、Saleae Logic 2、PulseView/sigrok** 原生导出格式；支持 **DC / 纹波 / UART / I²C / SPI / PWM / 复位与电源轨 / CAN / RS485 / USB**（含 I²C 30%–70% 上升时间与帧解码、SPI CPOL/CS 提前拉高、RS485 DE 提前拉低、CAN 差分极性与速率、USB D+/D- 上拉与极性、NRST 周期复位与欠压对照）。列名、单位行或仪器元信息缺单位时，工具返回 `missing_units` 而不输出任何数值。
- 图片可在预览上拖拽框选 ROI；PDF 可逐份填写页码（`pdf_pages`），不填默认前 4 页。
- 点击发送箭头后，对话中实时显示 Agent 的工具调用轨迹（SSE）。报告卡片区分状态徽章与置信度，可导出 Markdown 报告和 JSON 证据包。
- 「模型设置」可切换 `自动 / DeepSeek Harness / OpenAI 兼容 API / Gemini API / 离线确定性模式`，并内置连通性测试。API Key 默认只保存在页面内存中，仅在主动勾选「记住配置」时保存在本机浏览器 `localStorage`（随时可一键清除）；切换不同 OpenAI 兼容厂商预设时会自动清空原密钥以防误发。
- 每一轮诊断保存在 `.board_agent_sessions/<session_id>/`；同名附件按轮次编号保存（`R1-board.jpg`、`R2-board.jpg`），不会覆盖旧证据。
- 第 2 轮起不需要重传文件：后端会按内容哈希把前几轮的工程、照片与波形合并回本轮证据表，刷新页面会按 `sessionId` 从 `/api/session/<id>` 恢复历史记录。
- 「自动」模式按 DSH → OpenAI 兼容 API → Gemini 的顺序实际探测，全部不可用时才回退离线并在报告里写明原因。

## 接入嘉立创 EDA

### 直连桌面客户端

在支持命令行的专业版中打开工程并激活目标板图页，点「连接 EDA → 同步当前板」。诊断台随包提供读取脚本，可在本机其他端口运行。分析后从最新报告定位，含位号时可分别选择原理图与 PCB。只有读到对应的实际选中图元才显示成功。改动工程后请重新同步并分析。

### 使用扩展配对

在嘉立创 EDA 专业版「扩展管理器」中导入 [board-agent.eext](eda_extension/board-agent.eext)。启动本机诊断台后，在网页点「扩展配对」取得连接码（3 分钟有效），然后在 EDA 的 Board Agent 菜单：

| 菜单项 | 作用 |
| --- | --- |
| 连接诊断台（一次配对） | 绑定连接码并开始轮询定位指令；同一连接码拒绝另一个工程或另一块板 |
| 一键同步当前工程（全页原理图 + PCB） | 一次发送全部图页，附带工程与板号身份 |
| 发送当前图页 | 只发送当前激活的原理图页或 PCB |

诊断报告里每个疑点卡片的「在嘉立创 EDA 中定位高亮」按钮会向已配对的扩展下发只读定位指令；`documentUuid`、`documentType` 与 `objectIds` 由后端结合本轮工程索引补全，前端不猜测图页类型。扩展切换到目标图页、选中目标器件/网络/图元并缩放居中，目标已被删除或打开了其他工程时给出明确提示。

扩展 0.4.0 会把定位结果返回诊断台。工作台依次显示排队、领取和选中，遇到定位失败或超时会提示原因。仅最新一轮可以定位。跨板同名位号、图页与网络不一致等情况需要先核对工程。一次配对可以连续同步多批图页，浏览器确认收到图页后才从队列移除。

插件需要扩展的外部交互权限，发送目标为本机 `127.0.0.1:8765`。文档与走线均只读，插件不写入设计。扩展声明 `engines.eda >= 4.1.0`（菜单流程由模拟宿主验证，同包脚本已在 4.1.123 客户端直连验证）；反向定位依赖 `dmt_EditorControl` / `pcb_SelectControl` 的 BETA 接口，旧版本会提示不可用，整板同步仍可用。

重新打包并核验插件包：

```powershell
python -X utf8 scripts/build_eext.py          # 打包 + 逐字节核验
python -X utf8 scripts/build_eext.py --check  # 只核验
```

## 接入 MCP Server（供其他 AI Agent / IDE 调用）

Board Agent 提供零第三方依赖启动的标准 **MCP Server**（JSON-RPC 2.0 over stdio，支持换行分隔与 `Content-Length` 两种帧格式；注：仅图片 ROI 裁剪工具 `inspect_image_roi` 需要 Pillow），可将嘉立创 EDA 工程解析、网络拓扑追踪、原理图↔PCB 一致性核对、仪器原生 CSV 全协议波形分析（DC/纹波/UART/I²C/SPI/PWM/复位/CAN/RS485/USB）、多平台固件与运行态/崩溃/.map/.elf/.axf 联合诊断、ROI 裁剪与 92 类故障知识库直接暴露给 Claude Code、Cursor、Antigravity 等支持 MCP 的客户端：

```powershell
python -X utf8 -m board_agent.mcp_server
# 可选：限定只读根目录并预加载工程
python -X utf8 -m board_agent.mcp_server --root . --project 参考工程/STM32F103C8T6-Pro/ProPrj_STM32F103C8T6最小系统板pro_2026-12-07.epro
```

MCP 客户端配置示例（`mcpServers`）：

```json
{
  "board-agent": {
    "command": "python",
    "args": ["-X", "utf8", "-m", "board_agent.mcp_server", "--root", "."]
  }
}
```

共暴露 11 个只读工具（`load_eda_project`、`load_evidence_file` + 9 个确定性软硬联合分析与知识库工具，均标记 `readOnlyHint: true`）与 2 个只读资源（`board-agent://knowledge/catalog`、`board-agent://session/overview`）。

## 运行串口示例（可运行测试案例 B）

在包含本 README 的目录打开 PowerShell。纯 CLI 核心案例仅需 **Python 3.11 或更高版本、零第三方依赖**，直接复制下方 `--offline` 命令即可离线复算（如需完整网页图片/PDF 功能，请先执行 `python -m pip install -r requirements-web.txt`）。如需启用在线大模型决策，去掉 `--offline` 或传入 `--provider openai_compat|gemini|claude_cli` 即可；默认在线模式按 `BOARD_AGENT_DSH`、PATH、本机桌面版启动器 `C:/dsh/resources/runtime/cli/bin/dsh.cmd` 的顺序寻找入口。

```powershell
# 第 1 轮（预期：算出 PA9_TX 位宽 104.00 µs / 约 9615 baud，提示核对接收端波特率）
python -X utf8 -m board_agent examples/B/case.json --offline

# 第 2 轮（预期：识别 115200 baud 失配，要求仅调整接收端后受控复测）
python -X utf8 -m board_agent examples/B/case.json --add examples/B/followup.json --offline

# 第 3 轮（预期：绑定 tx.csv SHA-256 哈希，连续收到 55 后判复测完成）
python -X utf8 -m board_agent examples/B/case.json --add examples/B/followup.json --add examples/B/retest.json --offline
```

第一轮在 H4-15 的 `PA9_TX` 波形中找到约 104 µs 的位宽（9615 baud），并请求接收设置。第二轮收到 115200 baud 的设置，指出它与发送速率不一致，并要求改回发送速率复测。第三轮读取只改变接收端后连续收到 `55` 的模拟记录，完成这个软件案例。旧测量与旧配置保存在各自的输入文件中；追加文件按命令行顺序应用，同名字段采用最近一次提供的值。复测结论绑定到当时的 TX 波形 SHA-256，替换波形后旧复测自动作废。

## 另外两个案例（可运行测试案例 A / C）

| 案例 | 离线运行命令（零依赖，复制即跑） | 补测内容与预期结果 |
|---|---|---|
| A · 供电使能 | `python -X utf8 -m board_agent examples/A/case.json --offline`<br>`python -X utf8 -m board_agent examples/A/case.json --add examples/A/followup.json --offline` | 第 1 轮缺 EN，请求补测 `measure_en`；第 2 轮结合 U3-2、R7-1 和 F1-2 读数，将排查范围收窄至使能支路（阈值为示例案例筛查参数）。 |
| C · 输出纹波 | `python -X utf8 -m board_agent examples/C/case.json --offline`<br>`python -X utf8 -m board_agent examples/C/case.json --add examples/C/followup.json --offline` | 第 1 轮在 C5 两端算出 20.00 / 80.00 mVpp，因条件未对齐拒绝直接对比（`align_setup`）；第 2 轮补齐匹配条件后报告 `+60.00 mV` 变化，布局根因保留待受控对照。 |

三个案例的初诊、补测报告保存在各自的 `examples` 子目录，B 另有复测报告。运行时默认打印 Markdown；用 `--out 我的报告.md` 保存结果，或用 `--json --out 证据.json` 导出完整索引，包含工程及波形 SHA-256、原理图路径、PCB 对象 ID、选窗信息与复测绑定。模型生成的选择理由在不同运行间可能有差异。

## 接入自己的文件

1. 复制最接近的案例目录，修改 `case.json` 的 `id`、`kind`、`symptom`、`project`、`board` 和 `points`。工程路径相对于案例文件；板名必须与工程树一致。测点写为位号与焊盘号，例如 `["H4","15"]`。位号在同板出现重复时程序会报歧义并列出候选对象，要求按对象 ID 或网络二选一，不会静默返回错误网络。
2. 给全部输入声明来源。模拟用 `synthetic`，实测用 `measured`。提交补测时，案例编号和来源必须匹配。
3. 在 `captures` 中声明 CSV 文件、时间列、数值列、单位、测点与分析窗口。CSV 使用 UTF-8、逗号分隔、严格递增的时间。时间支持 s、ms、us、ns，电压支持 V、mV，UART 支持 0/1 逻辑列。窗口含两个端点，数值与时间列使用相同单位。
4. 每次新测量写到单独的补测 JSON，按示例添加 `captures` 或 `notes`。证据不足时保存本轮报告，按建议补测后追加文件重跑。
5. 默认运行会把现象、映射、计算摘要与补测配置交给所选后端的模型。原始工程和 CSV 留在本机。模型请求失败会返回错误；需要仅用规则时显式选择 `--offline`。

## 工程与验证范围

示例使用 `参考工程/TPS54331-DCDC` 和 `参考工程/STM32F103C8T6-Pro` 中已下载的两份工程。另行获取时，在工程编辑器里使用“文件 → 另存为 → 工程另存为（本地）”，选 epro（V2 格式），并把案例的 `project` 改为实际文件名。硬件设计归原作者，来源见[降压板项目](https://oshwhub.com/sensensen123/dcdc)与[串口板项目](https://oshwhub.com/dcolaniaxcmn/stm32f103c8t6-zui-xiao-xi-tong-ban-pro)。

统一解析内核覆盖 V2（`.epro`/`.epro2`）与 V3/V4（`.eprj3`/`.esch2`/`.epcb2` 及插件直传源码），并处理记录 `ticket` 合并（`ticket: null` 视为无票）、同一 UUID 的多个 `DOCHEAD` 块合并回放、空体/`null`/空串删除、`DELETE_DOC` 整页作废、旋转与镜像元件的引脚映射、T 型节点、网标、PCB 圆弧长度、换层过孔、最近地过孔、铺铜线索与去耦电容距离。

原理图引脚映射使用嘉立创元件格式的「先顺时针旋转、再水平镜像」变换，导线端点匹配容差 0.5，兼容 `positionX`/`positionY` 与多符号流各自的 UUID。未能解出的引脚显式记录在 `unresolved_pins`；由同板 PCB 焊盘推断出的网名单独记在 `pcb_inferred_pins`，不会抹除原理图断线证据。直线长度与圆弧长度分开统计，换层次数以实际过孔数为准。

同一轮上传来自不同工程或板号的文件时，后端记录 `CROSS_BOARD_WARNING` 并禁止跨板原理图↔PCB 联合断言；没有工程/板号身份的散页按来源文件各自成组，不会跨来源配对。长度单位从文档记录探测，探测不到时标为 `unknown` 并给出告警，不会一律当成 mil，去耦距离在单位未知时也不套用 mil 阈值。去耦电容只统计未标 DNP 且另一端接地的器件。焊盘绝对坐标由封装库推算，报告会给出与同网络走线端点的重合率作为可信度。

模型输出必须通过后端 Schema 校验：summary 非空、hypotheses 0..4 项、category/status/confidence 属于枚举、checks 1..4 条、证据编号必须存在于本轮证据表（含工具在循环中新建的 ROI 证据）。`location` 里的 `ref`/`pin`/`net`/`document_uuid`/`object_ids` 必须在同一块板的同一对象上，跨板定位直接拒绝。标为 `confirmed` 的候选必须引用至少一项非 E0 且非纯静态设计文件的实测/对照/复测证据，否则自动降级为 `hypothesis`；顶层 `conclusion_status` 由后端按校验后的候选推导，没有任何 `confirmed` 候选时不会保留 `confirmed`。校验不通过时最多要求模型修正一次，仍不通过则回退到确定性离线报告。

模型后端通过 `board_agent/model_driver.cjs` 替换默认 runner 并显式传入空工具列表，模型进程没有任何宿主工具；九个只读软硬联合分析与知识库工具全部由 Python 执行，单轮工具调用总数上限 12 次。

安全边界：DSH 启动器只从服务端环境变量、`PATH` 与固定回退路径解析，HTTP 请求体不能指定可执行文件；自定义 API Base 不会复用服务器环境变量里的 API Key；Gemini 密钥走 `x-goog-api-key` 请求头，不出现在 URL；所有写入响应与会话文件的错误信息都会做密钥脱敏。

```powershell
python -X utf8 -m unittest -v
```

## 复现本地验证

在源码项目根目录运行以下命令。网页检查使用临时会话、离线演示和模拟 EDA 宿主，关闭测试后会清理临时会话。它要求本机已安装 Node.js、Playwright 和对应的 Chromium。可用 `BOARD_TEST_CHROMIUM` 指定浏览器路径。

```powershell
python -X utf8 -m unittest discover -s tests -q
python -X utf8 scripts/build_eext.py --check
node scripts/check_desk.cjs
```

在 Windows 的新 Python 3.11 虚拟环境安装 `PyInstaller>=6,<7`、`Pillow>=10,<14` 和 `PyMuPDF>=1.24.3,<2` 后，可构建完整便携目录。输出目录应为新路径。

```powershell
python -X utf8 scripts/build_windows.py .\dist\BoardAgent
.\dist\BoardAgent\BoardAgent.exe --self-test
node scripts/check_desk.cjs .\dist\BoardAgent\BoardAgent.exe
```

## 验收对照表（对照立项目标）

| 验收项目 | 命令 / 入口 | 预期结果与证据 | 状态 |
|---|---|---|---|
| **自动化回归测试** | `python -X utf8 -m unittest -v` | 416 项检查（集中于 `tests/`，不依赖本机 DSH 安装，覆盖解析、9 个只读工具、仪器原生 CSV 与 I²C/SPI/PWM/复位/CAN/RS485/USB 波形分析、多平台固件（STM32 HAL/LL、ESP32、Arduino、Zephyr、.ld）与 HardFault/ESP32 RISC-V/RTOS/VTOR/Flash/.map 运行态联合诊断、92 条故障知识库、MCP Server、零依赖 Web 懒加载、GBK 输出、安装态降级、会话、插件协议、Agent Loop 与安全边界） | ✅ 已达成 |
| **EDA 插件包同步** | `python -X utf8 scripts/build_eext.py --check` | `eda_extension/board-agent.eext`（v0.4.0，含图标/README/CHANGELOG）与 `board_agent/bundled/board-agent.eext` 逐字节一致（`ok: true`） | ✅ 已达成 |
| **案例 A · 供电使能** | `python -X utf8 -m board_agent examples/A/case.json --offline` 及追加 `followup.json` | 缺 EN 请求 `measure_en`；补测后定位到使能支路（`compare_en`），报告见 `examples/A/` | ✅ 已达成 |
| **案例 B · UART 乱码** | `python -X utf8 -m board_agent examples/B/case.json --offline` 及追加 `followup.json`、`retest.json` | 算出位宽 `104.00 µs / 9615 baud`，识别 `115200` 失配，受控复测绑定 `tx.csv` 哈希后判 `complete`，报告见 `examples/B/` | ✅ 已达成 |
| **案例 C · 输出纹波** | `python -X utf8 -m board_agent examples/C/case.json --offline` 及追加 `followup.json` | 算出 `20.00 / 80.00 mVpp`；条件缺失拒绝直接对比（`align_setup`）；补齐匹配条件报告 `+60.00 mV`，报告见 `examples/C/` | ✅ 已达成 |
| **三端波形复算（案例 B）** | CLI、`/examples`、首页 `/` 上传 | 三端一致算出位宽 `104.00 µs / 9615 baud`；CLI 与 `/examples` 绑定 `H4-15 / PA9_TX`，首页由描述或 Agent 工具关联物理测点 | ✅ 已达成 |
| **双工程与安全防线** | 首页上传两份 `.epro`；反例见 `tests/test_audit_regression.py` | 完整解析两份工程（含前置 `FOOTPRINT` 的第二块 PCB）；双 `-` 位号报歧义；静态材料不可标 `confirmed`；跨板触发 `CROSS_BOARD_WARNING` | ✅ 已达成 |

## 模型接入与兼容性验证记录

本项目通过统一 Provider 抽象层支持多模型接入，**默认内置离线确定性模式**，并可在网页左下角「模型设置」或 CLI `--provider` 切换：

| 接入方式 / 厂商 | 接入配置 | 已验证状态与复现方式 |
|---|---|---|
| **离线确定性基线**（零外部依赖） | `--offline` 或网页选「离线确定性模式」 | ✅ 已实测通过：`python -X utf8 -m unittest -v`及案例 A/B/C/D/E/F1/F2/G/H/I 全部复算 |
| **本机 CLI 已配置的模型** | 手动选择 `--provider claude_cli` 或同名网页选项。要求已配置 Claude Code CLI，纯文本，使用本机登录 | 已通过公开示例实测。当前环境返回 `deepseek-v4-pro`，详情见[联调记录](docs/客户端与模型联调-2.6.md) |
| **DeepSeek Harness (`dsh`)** | 本机 `dsh`（通过 `model_driver.cjs` 显式传 `tools: []`，仅允许 Python 执行 9 个只读软硬联合与知识库工具） | ✅ 驱动与协议已接入（实际模型名及版本自动记录在每份报告的 `model_trace` 中） |
| **OpenAI 兼容多模态 API** | 环境变量或网页抽屉填写 `BOARD_AGENT_API_BASE` / `BOARD_AGENT_API_KEY` / `BOARD_AGENT_MODEL`（支持 DeepSeek / OpenAI / OpenRouter / 硅基流动 / Ollama） | ✅ 协议与原生 Tool Calling 已实现并通过模拟端到端回归（`tests/test_agent_loop.py`、`tests/test_audit_regression.py`） |
| **Google Gemini API** | 环境变量或网页抽屉填写 `GEMINI_API_KEY` / `BOARD_AGENT_GEMINI_MODEL`（通过 `x-goog-api-key` 请求头鉴权） | ✅ 协议与原生 Function Calling 已实现并通过模拟端到端回归 |

## 现有限制与适用边界

- 波形实验台的三个案例基于两份真实开源 `.epro` 工程与明确标记为 `synthetic` 的模拟测量数据完成软件验证；真实硬件实测需替换为现场采集 CSV、板照及受控返修记录。
- PCB 寄生路径与去耦电容距离检查提供几何线索与验证建议，不替代场求解或完整 SI/PI 仿真。
- 嘉立创 EDA 扩展反向定位依赖 `dmt_EditorControl` / `pcb_SelectControl` / `sch_SelectControl` API，要求专业版 `>= 4.1.0` 且开启扩展外部交互权限。

## 项目演示视频

- **B站完整版介绍视频**（2分18秒 · 全程配音+中文字幕）：https://www.bilibili.com/video/BV1SgUSzbEu2/
- **抖音完整版介绍视频**（4:3 & 3:4 原生双封面）：https://www.douyin.com/video/7722366076268465418
- **抖音实机直连 EDA 双向高亮演示（v2.9）**：https://www.douyin.com/video/7724599817246133547
- **GitHub v2.9.0 Release**（附 Windows 便携版 `BoardAgent-v2.9.0-win64.zip` 与嘉立创 EDA 插件 `.eext` v0.4.0）：https://github.com/HAJImi0507/jlceda-board-agent/releases/tag/v2.9.0
- 详细操作与评委验收步骤见 [docs/USER_GUIDE.md](docs/USER_GUIDE.md)。

## 开源协议

本项目软件代码采用 [MIT License](LICENSE) 开源；`参考工程/` 下的两份 `.epro` 硬件工程版权归原作者所有，来源已在上方标注。

#嘉立创EDA AI生态热身赛
