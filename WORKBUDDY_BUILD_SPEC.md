# WorkBuddy 最终版参赛 Agent 开发规格书（Build Spec）

> **项目名称**：首板故障反推与软硬物理联合诊断 Agent（`Board Agent` 最终版）
> **参赛赛道**：嘉立创 EDA AI 生态热身赛 — **AI Agent 赛道**
> **项目根目录**：`C:\Users\12426\Desktop\嘉立创热身赛\首板故障反推与软硬物理联合诊断 Agent`
> **前置依据**：已通过 Antigravity × Codex 联合审核，全部已核实缺陷详见同目录 [JOINT_REVIEW_REPORT.md](JOINT_REVIEW_REPORT.md)。

---

## 0. 给 WorkBuddy 的执行原则（务必遵守）

1. **先读再改**：开工前完整阅读 [JOINT_REVIEW_REPORT.md](JOINT_REVIEW_REPORT.md)、[立项方案.md](立项方案.md) 及 `board_agent/`、`eda_extension/` 现有源码。
2. **以终为始、避免过度工程**：保持纯 Python 后端（标准库 + 轻量必要依赖）+ 原生 HTML/CSS/JS 前端（无需引入重型构建框架，保证评委 `pip install` 后一条命令启动），但必须把 **Agent 工具调用闭环、统一证据内核、EDA 双向插件、严格防幻觉校验** 做扎实。
3. **不破坏现有回归**：改造过程中必须持续运行并扩展 `python -X utf8 -m unittest -v`，所有既有和新增测试必须 100% 通过。
4. **严格区分实测与模拟**：所有示例案例必须保留明确 `source` 标记（`synthetic` / `measured`），绝不伪造实测数据。

---

## 1. 最终版目标架构（一核三端 + 真 Agent Loop）

```text
┌────────────────────────────────────────────────────────────────────────────┐
│  前端交互层                                                                 │
│  [1] 联合诊断工作台 (/)  [2] 案例复现与对比 (/examples)  [3] 嘉立创EDA插件 (.eext) │
│      · 多轮会话/拖拽上传/波形Canvas/图片交互ROI框选/SSE进度流  · 整板同步 + 反向高亮定位 │
└───────────────────────────────┬────────────────────────────────────────────┘
                                │ HTTP + JSON / SSE
┌───────────────────────────────▼────────────────────────────────────────────┐
│  统一诊断引擎 (board_agent/core/) — CLI 与 Web 100% 复用同一管线              │
│  ┌─────────────────────┐  ┌──────────────────────┐  ┌────────────────────┐ │
│  │ Unified EDA Parser  │  │ Deterministic Tools  │  │ Session & Evidence │ │
│  │ · .epro/.epro2 (V2) │  │ · 波形/UART/纹波计算  │  │   Store (JSON持久化)│ │
│  │ · .eprj3/.esch2/    │  │ · 原理图↔PCB↔BOM核对 │  │ · 多轮增量证据      │ │
│  │   .epcb2 (V3/V4)    │  │ · PCB寄生/回流路径分析│  │ · SHA-256 & 修订绑定│ │
│  │ · 旋转/镜像/删除回放 │  │ · 固件引脚复用解析    │  │ · 跨板隔离检查      │ │
│  └──────────┬──────────┘  │ · 动态ROI局部放大裁剪 │  └─────────┬──────────┘ │
│             └─────────────┴──────────┬───────────┴────────────┘            │
│                                      ▼                                     │
│  ┌──────────────────────────────────────────────────────────────────────┐  │
│  │ Tool-Calling Agent Orchestrator (最多 6 轮自主工具调用, 严格只读沙箱)  │  │
│  │ · Provider 抽象: OpenAI兼容API / Gemini API / DSH / Offline规则回退   │  │
│  │ · 强Schema校验 + 结论状态机(confirmed/hypothesis/ruled_out/out_of_scope)│ │
│  └──────────────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. 分阶段实施清单与验收标准

### P0 必做（直接消除全部高危与核心中危缺陷）

#### P0-1：统一 EDA 解析内核（`board_agent/eda_parser.py`）
取代分散在 `evidence.py` 和 `design_review.py` 中的两套不兼容解析逻辑，统一产出结构化 `BoardIR`：
- **格式全覆盖**：
  - 支持 `.epro` / `.epro2`（V2 ZIP：`project.json` + `PCB/*.epcb` + `SHEET/*/*.esch`）。
  - 支持 `.eprj3` + `.esch2` + `.epcb2`（文件夹或 ZIP，含嘉立创 EDA 插件直传源码）。
  - 同步更新网页 `<input accept=...>`、文件夹过滤器与后端白名单。
- **修复全部已核实解析 Bug**：
  1. **删除与版本回放**：解析 `DOCHEAD` 文档记录时，按 `ticket` 升序合并（相同 `ticket` 保留靠后者）；当 body 为空、JSON `null` 或 JSON 空字符串 `""` 时必须移除对应 `(type, id)` 记录；遇到 `DELETE_DOC`（`isDelete: true`）标记整份文档作废并剔除。
  2. **位号歧义防护**：绝不用 `(Designator, pin)` 作为静默覆盖的字典键。保留 `component_id`（如 `e228`、`e240`）作为主键；当按 `(ref, pin)` 查询命中多个对象（如 TPS54331 板上的双 `-` 位号）时，显式返回 `ambiguous_matches` 并要求调用方/用户按对象 ID 或网络二选一，禁止静默返回错误网络。
  3. **原理图完整引脚映射**：对所有 `COMPONENT` 实现完整的 2D 仿射变换（支持 `rotation` 任意角度与 `isMirror` 水平镜像），导线端点匹配使用坐标容差（如 `epsilon = 0.5`），支持线段中间 T 型节点（point-on-segment）与 `NETLABEL` / 电源网络符号解析；未能解出的引脚显式记录 `unresolved_pins`，不静默丢弃。
  4. **PCB 寄生与回流路径增强**：
     - 显式探测记录格式版本（V3/V4 单位转换），禁止盲目全标 `mil`。
     - 计算网络走线拓扑：除总长与最长段外，增加**圆弧（ARC）长度**、**换层过孔计数**、**最近地过孔距离**（地网正则：`^(A|D|P)?GND.*|^VSS.*` 忽略大小写）、**铺铜/参考层存在性线索**，以及针对电源/开关节点（如 `SW/LX/BOOT/VOUT/FB/3V3/5V`）检查**就近去耦电容（C*）焊盘到 IC 电源脚的欧氏距离**。
  5. **板级身份绑定（防跨板串扰）**：每个文档携带 `board_identity = {project_name, project_uuid, board_name, document_uuid, domain, sha256}`。若同一轮同时上传来自不同工程/板号的设计文件，后端记录强告警 `CROSS_BOARD_WARNING`，且禁止自动做跨板原理图↔PCB 联合断言。
- **验收标准**：
  - 项目自带的两份 `.epro` 工程可直接从首页网页上传并成功解析出器件、引脚与走线。
  - 负例单元测试通过：双 `-` 位号触发歧义报错/选择；JSON 空串删除线与 `DELETE_DOC` 彻底移除；90° 旋转与镜像元件引脚映射正确；异板同名 `R7` 触发跨板隔离告警。

#### P0-2：统一确定性工具箱（`board_agent/tools.py`）
封装 6 个**严格只读、确定性、可追溯**的硬件分析工具，同时供 CLI、Web 与 Agent Loop 调用：
1. `query_components(query, designator=None, net=None, dnp_only=False)`：按关键词/位号/网络查器件详情、封装、BOM/DNP 状态、所有引脚网络及 PCB 坐标。
2. `trace_net_topology(net_name)`：返回原理图引脚连接（含 `unresolved` 列表）+ PCB 焊盘、走线（含线宽/层/圆弧）、过孔与最近地孔、去耦电容距离及几何风险线索。
3. `check_design_consistency()`：自动比对原理图 vs PCB 器件与网络差异、列出标记 DNP/不入 BOM 的器件、检查单引脚悬空网络与高风险电源去耦缺失。
4. `analyze_waveform(evidence_id, channel=None, window=None, task="auto")`：
   - 统一复用并升级 `evidence.capture()`：支持 `auto` / `dc` / `ripple` / `uart` 模式。
   - **单位显式核验**：列名或声明缺少时间/电压单位时，明确返回 `missing_units` 告警，不默默按无单位数字输出。
   - **UART 通用增强**：除精确识别 `0x55/8N1`（补充校验帧前空闲时长）外，对通用串口逻辑波形增加基于最短脉冲宽度的波特率估计与常见标准波特率（9600/19200/38400/57600/115200/921600）拟合误差报告。
   - **纹波对照增强**：从 CSV 时间轴反算实际采样率与窗口覆盖时长，与用户手填仪器条件核对一致性。
5. `parse_firmware_config(evidence_id)`：支持 `.ioc`（STM32CubeMX 键值对）、`.c`/`.h`、`.txt`（UTF-8 / GB18030 自动解码），提取 GPIO 引脚配置（如 `PA9 -> USART1_TX`）、复用/方向、波特率宏（`BaudRate`、`115200` 等），并与已加载的 `BoardIR` 网络名自动交叉比对冲突。
6. `inspect_image_roi(evidence_id, x1, y1, x2, y2, reason)`：按归一化坐标 `[0..1]` 从原始高清板照或波形截图裁剪局部高分辨率图像（不低于 1200px 边长），注册为新证据子项（如 `E2-ROI-1`）并送入下一轮视觉推理，供 Agent 自主核查细间距焊点、丝印方位或示波器刻度。

#### P0-3：多模态 Agent 编排器与统一模型适配层（`board_agent/agent.py` & `board_agent/providers.py`）
- **真正的工具调用循环（Agent Loop）**：
  - 首轮仅向模型提供：用户描述 + 证据目录卡片（文件类型、尺寸、哈希、工程总览统计）+ 必要的初始图像，**绝不把 130KB 截断文本硬塞进一次调用**。
  - 模型通过标准 Function Calling（或受控 JSON Action 协议，兼容不支持原生 tool_call 的后端）按需调用上述 6 个只读工具，最多执行 6 步，实时产出结构化 `trace`（供前端 SSE 展示推理轨迹）。
  - 严禁注入任何 shell / 文件写入 / 网络请求工具（彻底修复 CLI 仅靠文字禁用工具的安全风险）。
- **多模型 Provider 抽象（`providers.py`）**：
  1. `openai_compat`：支持任意 OpenAI 兼容多模态接口（DeepSeek / OpenAI / OpenRouter / 硅基流动 / Ollama），配置项：`BOARD_AGENT_API_BASE`、`BOARD_AGENT_API_KEY`、`BOARD_AGENT_MODEL`（亦可在网页设置抽屉临时配置，不落盘泄露 Key）。
  2. `gemini`：可选支持 `GEMINI_API_KEY` + Gemini 多模态模型。
  3. `dsh`：保留本机 `DeepSeek Harness` 驱动，补齐 `C:/dsh/resources/runtime/cli/bin/dsh.cmd` 回退，并把实际使用的 `provider` + `model` 从 `model_driver.cjs` 回传并写入诊断报告！
  4. `offline`：无模型/断网时，运行确定性工程核对 + 波形计算 + 规则诊断，CLI、`/examples` 与首页均可降级展示完整结构化证据与规则建议（修复 `/examples` 硬编码 `offline=False` 导致无 DSH 无法演示的问题）。
- **严格输出协议与后端硬校验**：
  诊断报告 JSON 必须通过后端 Schema 校验（否则自动要求模型修正重试最多 1 次，仍不通过则返回错误 + 已提取的确定性证据）：
  ```json
  {
    "summary": "非空一句话总评",
    "conclusion_status": "confirmed | hypothesis | out_of_scope",
    "hypotheses": [
      {
        "category": "漏件 | 虚焊 | 设计缺陷 | 引脚配置 | 其他",
        "status": "confirmed | hypothesis | ruled_out",
        "confidence": "high | medium | low",
        "location": {
          "label": "R7-1 / EN",
          "ref": "R7",
          "pin": "1",
          "net": "EN",
          "document_uuid": "可选",
          "object_ids": ["可选PCB/SCH图元ID"]
        },
        "observation": "基于证据的客观观察",
        "evidence": ["E1", "E2-ROI-1"],
        "counter_evidence": "未满足或存在矛盾的线索（无则写无）",
        "repair": "本板验证与返修步骤（含先决电测条件）",
        "revision": "下版原理图/PCB/固件改版对策",
        "verify": "区分方法与可量化复测通过条件"
      }
    ],
    "checks": [
      {
        "id": "check_1",
        "instruction": "下一步最能区分候选原因的可执行检查",
        "expected_if_true": "若该假设成立的预期现象",
        "expected_if_false": "若不成立的预期现象",
        "evidence": ["E1"]
      }
    ],
    "out_of_scope_notes": ["超出当前材料可确认范围的事项"],
    "model_trace": {
      "provider": "...",
      "model": "...",
      "mode": "agent_loop | offline",
      "tool_calls": []
    }
  }
  ```
  - **硬校验规则**：
    - `summary` 必须非空；`hypotheses` 长度 `0..4`；`category` 与 `status` 必须严格属于枚举值；`checks` 长度 `1..4` 且每条非空。
    - `evidence` 中所有 ID 必须存在于本会话真实证据表中；当 `status == "confirmed"` 时，必须包含非 `E0` 的实测/对照/复测证据，否则自动降级为 `hypothesis` 并加告警！
    - 如果 `location.ref` 或 `location.net` 声称出自工程文件，后端校验其是否真实存在于 `BoardIR` 中，杜绝模型凭空编造位号。

#### P0-4：会话持久化、多轮补测状态机与附件解析修复（`board_agent/session.py` & `intake.py`）
- **会话存储**：每次诊断生成 `session_id`，在 `.board_agent_sessions/<session_id>/` 保存会话状态 JSON 与去重后的附件副本（按 `sha256` 命名，避免刷新页面丢失、避免多轮重复 Base64 上传）。
- **同名文件版本保留**：补测上传同名 `board.jpg` 或 `tx.csv` 时，按轮次编号保存（如 `R1-board.jpg`、`R2-board.jpg`），绝不覆盖旧证据，使修复前后对照可追溯。
- **复测版本绑定**：CLI 与 Web 的 `retest` 结论必须记录对应的输入捕获 `sha256`（如 `tx_sha256`）；若用户更换了新的 TX 波形，旧 `retest` 自动标记为过期，不得继续判定 `complete`。
- **补全文件解析边界修复**：
  - ZIP 解包支持提取其中的设计文件 + CSV + 图片 + PDF + 固件文件（`.ioc/.c/.h/.txt`），并对任何跳过的未知文件给出明确提示，绝不静默丢弃。
  - 支持每个 PDF 独立指定页码（如前端按文件配置页码映射 `pdf_pages: {"doc1.pdf": "1,3", "doc2.pdf": "1"}`）。
  - TXT/CSV 优先 UTF-8-SIG，失败自动回退 GB18030，且截断告警按**字符数**（`len(text) > 12000`）判断，修正字节/字符混用 Bug。
  - 修复 `web.py` 全局 `RUN_LOCK` 问题：移除读请求体前的阻塞锁，为 HTTP 请求读取设置显式超时，允许按 `session_id` 独立并发控制。

---

### P1 提分亮点（评委眼前一亮的“AI Agent + 嘉立创 EDA 生态”杀手锏）

#### P1-1：嘉立创 EDA 插件升级为双向协同（`eda_extension/` + `board_agent/eda_bridge.py`）
参考本机已有的 `easyeda-api` 规范，升级 `eda_extension` 并新增自动打包脚本 `scripts/build_eext.py`：
1. **一键整板同步（替代逐页粘码）**：
   - 在 EDA 菜单提供「连接诊断台（一次配对）」「一键同步当前工程（全页原理图 + PCB + 项目信息）」以及「发送当前图页」。
   - 发送数据时附带 `projectUuid`、`projectName`、`boardName`、`documentUuid`、`documentType`、`title`，彻底解决跨板身份缺失问题。
   - 修复 `eda_pair.py` 先 `pop` 后响应的丢包问题（改为消费 ACK 机制 + 统一单页/整板传输大小限制）。
2. **诊断结论反向高亮定位（Back-Annotation）**：
   - 诊断报告里的每一个疑点卡片提供「在嘉立创 EDA 中定位高亮」按钮。
   - 点击后本机服务向已配对的 EDA 扩展下发只读定位指令 `{action: "locate", documentUuid, ref, net, objectIds}`；插件收到后自动切换到对应图页（`dmt_EditorControl.openDocument` / `activateDocument`），调用 `pcb_SelectControl` / `sch_SelectControl` 选中目标器件/焊盘/走线并缩放居中，弹出 Toast 提示疑点摘要！（若目标对象已被删除或当前打开了其他工程，插件弹出明确提示，绝不静默误选）。
3. **版本兼容说明**：在扩展文档与安装提示中明确支持的嘉立创 EDA 专业版版本要求及外部交互权限配置步骤。

#### P1-2：专业硬件联合诊断工作台 UI（`board_agent/web_assets/`）
升级首页 `/` 与示例页 `/examples`（保持零构建、原生 ES Module + 现代深色/工程风双态或高对比工程仪表盘风格）：
- **SSE 实时 Agent 推理轨迹面板**：点击「分析故障」后，实时显示 Agent 正在执行的每一步（如 `① 解析 .epro 工程 (32 器件, 18 网络)` → `② 调用 analyze_waveform 计算 PA9_TX 波特率 = 9615 baud` → `③ 调用 inspect_image_roi 放大 U3 引脚区域` → `④ 生成证据校验报告`）。
- **可视化物证联动**：
  - 上传 CSV 后即时绘制交互式波形 Canvas（可查看峰值、均方差、时间窗）。
  - 上传高清板照后支持缩略图预览与**鼠标拖拽自由框选 ROI**，并在报告卡片中直接高亮展示 Agent 自主裁剪放大的局部图（如 `E2-ROI-1`）。
  - 上传 PDF 后可按单份文件分别输入页码。
- **结构化诊断卡片 + 专业报告导出**：
  - 区分状态徽章（已验证结论 / 待验证假设 / 已排除 / 超出范围）与置信度标签；每个证据标签可点击查看原始摘录或联动 EDA 高亮。
  - 一键导出 **Markdown 工程诊断报告**（含完整证据索引、SHA-256、模型版本、工具调用轨迹）与 **JSON 可复现证据包**。
- **模型配置抽屉**：支持在页面切换后端模式（`OpenAI 兼容 API` / `Gemini API` / `DSH` / `离线确定性模式`）并内置连通性测试按钮。

---

### P2 锦上添花（视时间推进）

- 增加一例完整的**“可推翻错误假设”多轮演示案例**（可在现有 A/B/C 基础上新增 Case D：`漏装上拉或 MCU 引脚复用配置冲突 + 含模拟板照与固件 .ioc`，展示第一轮给出两个候选 → 补测反证排除其一 → 修复复测升级为 `confirmed` 的完整闭环）。
- 完善竞赛提交包脚本与文档：统一更新中文 `README.md`、验收对照表（覆盖模型名称、版本、样例、预期、运行命令与离线/在线双验证方式），以及 3 分钟评委演示脚本。

---

## 3. 交付与验收检查表（WorkBuddy 完工前必须逐项自检）

1. **自动化测试全绿**：
   - 运行 `python -X utf8 -m unittest -v`，所有原有 13 项测试 + 新增测试（至少覆盖：`.epro`/`.eprj3` 统一解析、双 `-` 位号歧义、JSON 空串与 `DELETE_DOC` 删除线、旋转/镜像元件引脚映射、跨板警告、ZIP 混合附件、单 PDF 独立页码、GBK 文本解码与字符截断提示、非法模型输出与伪造位号拦截、替换 TX 后旧 `retest` 失效、插件 ACK 防丢包与定位指令队列、Agent 工具循环 Mock 端到端测试）全部通过。
2. **三端一致性实测**：
   - 用同一份案例 B（`STM32F103C8T6`）分别从 **CLI**、**`/examples`**、**首页 `/` 上传**进入，三端得到的位宽（约 104 µs / 9615 baud）、测点与诊断规则完全一致。
   - 在**断网/无 DSH** 环境下，用离线模式完整跑通 CLI 与网页三个示例及首页自由上传解析。
3. **插件包同步验证**：
   - 运行 `scripts/build_eext.py` 重新打包 `eda_extension/board-agent.eext`，校验包内 `extension.json` 和 `dist/index.js` 与源码逐字节一致。
4. **干净仓库自包含核查**：
   - 核对 `git status` 与 `.gitignore`，确保所有源码、前端资源、插件与必要测试夹具（或清晰的离线演示夹具）完整可复现，无残留临时文件，中文 `README.md` 与实际命令 100% 对齐。
