# Board Agent 用户与评委操作手册

> **适用版本**：`首板故障反推与软硬物理联合诊断 Agent`（Git 提交 `2a2070c`）
> **支持环境**：Windows / macOS / Linux，Python 3.11 或更高版本
> **核心理念**：所有分析工具严格只读，不修改用户的原理图、PCB、波形或照片原文件；无外网、无大模型账号时仍可使用「离线确定性模式」完整验收。

---

## 一、快速启动（1 分钟跑起来）

打开终端（Windows PowerShell），进入项目目录：

```powershell
cd "C:\Users\12426\Desktop\嘉立创热身赛\首板故障反推与软硬物理联合诊断 Agent"
```

### 1. 安装网页端依赖（仅 2 个轻量包）

```powershell
python -m pip install -r requirements-web.txt
```

> 仅使用 CLI 命令行时无需安装任何第三方包；网页端仅需 `Pillow`（图片/ROI 裁剪）和 `PyMuPDF`（PDF 渲染与文本提取）。

### 2. 运行全量自动化自测（验证环境正常）

```powershell
python -X utf8 -m unittest -v
```

预期输出末尾为：

```text
Ran 169 tests in ~18s
OK
```

### 3. 启动本机诊断工作台

```powershell
python -X utf8 -m board_agent.web
```

终端打印 `Board Agent: http://127.0.0.1:8765/` 后保持窗口运行，用浏览器打开：
- **联合诊断工作台（自由多模态输入）**：`http://127.0.0.1:8765/`
- **示例案例交互台（案例 A / B / C）**：`http://127.0.0.1:8765/examples`

---

## 二、网页端操作指南

### 1. 模型与后端配置（右上角「模型与后端」）

点击首页右上角 **「模型与后端」** 按钮，可按需切换 5 种模式并点击 **「连通性测试」**：

| 模式 | 适用场景 | 所需配置 |
|---|---|---|
| **自动（默认）** | 按 `DSH → OpenAI 兼容 API → Gemini` 顺序探测；若全部未配置或运行失败，自动回退到离线确定性模式 | 无需额外配置即可直接运行 |
| **离线确定性模式** | **评委无网络 / 无 API Key 验收首选**：完整运行 EDA 解析、原理图↔PCB 核对、波形计算、固件引脚冲突检查与规则诊断 | 无需密钥、无需外网 |
| **OpenAI 兼容 API** | DeepSeek API、OpenAI、OpenRouter、硅基流动、本地 Ollama 等多模态接口 | 填写 `API Base`、`API Key`、`模型名`（或配置环境变量 `BOARD_AGENT_API_BASE` / `BOARD_AGENT_API_KEY` / `BOARD_AGENT_MODEL`） |
| **Gemini API** | Google Gemini 多模态接口（支持原生函数调用） | 填写 `Gemini API Key` 与模型名（或配置 `GEMINI_API_KEY`） |
| **DeepSeek Harness** | 本机已安装并登录 `dsh` 的环境 | 自动查找 `BOARD_AGENT_DSH`、`PATH` 或 `C:/dsh/resources/runtime/cli/bin/dsh.cmd` |

> **隐私与安全说明**：默认情况下，网页输入的 API Key 仅保存在当前标签页内存中，不落盘；仅当你主动勾选「记住配置」时才会保存在本机浏览器 `localStorage`（随时可点「清除配置」一键删除）。切换不同的 OpenAI 兼容厂商预设时会自动清空原 API Key 防止误发；HTTP 请求不会复用或外泄服务端环境变量密钥，所有错误日志均先脱敏再截断。

---

### 2. 首页联合诊断工作台（`/`）完整流程

1. **填写故障现象**：在「故障描述与补测记录」中写明板本、工况、测点与预期读数（例如：`上电后 3V3 输出仅 0.4V，输入 VIN=12V 正常`）。
2. **添加多模态证据**（支持单轮合计解包上限 48 MiB、160 个文件、16 张图片或 PDF 页）：
   - **嘉立创 EDA 工程**：点击「选择文件」上传 `.epro` / `.epro2` / `.eprj3` / `.esch2` / `.epcb2` 或 `.zip`；也可点「选择 EDA 工程文件夹」直接选中目录工程；或点「从 EDA 导入」直连客户端。
   - **波形 CSV**：首列需为严格递增时间，建议列名带单位（如 `time_us,out_mV` 或 `time_us,tx`）；上传后列表下方会**自动绘制波形预览图**。若缺少单位，系统会明确告警 `missing_units` 而不会盲目输出无单位数字。
   - **高清板照 / 波形截图**：上传 `.png`/`.jpg`/`.webp` 后显示缩略图，可点击 **「框选 ROI」** 在大图上按住鼠标拖拽框选焊点或丝印局部区域；此外在线 Agent 在推理中也会自主调用 `inspect_image_roi` 局部放大复查。
   - **PDF 资料**：上传后每份 PDF 可独立填写页码（例如 `1,3,7`），留空默认读取前 4 页。
   - **固件配置**：直接上传 `.ioc`（STM32CubeMX）、`.c`、`.h` 或 `.txt`（自动兼容 UTF-8 与 Windows GB18030 编码）。
3. **点击「分析故障」**：
   - 右侧「Agent 推理轨迹」通过 SSE 实时滚动展示每一步只读工具调用（器件查询、网络拓扑、一致性核对、波形计算、固件解析、ROI 放大、故障知识库检索）。
   - 下方生成结构化诊断卡片：包含**结论状态徽章**（已验证结论 / 待验证假设 / 已排除 / 超出范围）、置信度、证据编号芯片、反证说明、本板返修步骤、下版改版对策与可量化复测判据。
4. **多轮补测追问**：
   - 按「下一步检查」补测后，直接在输入框补充新读数或追加新附件，点击 **「根据补充证据重新分析」**。
   - **无需重传首轮文件**：后端自动从 `.board_agent_sessions/<session_id>/` 合并前轮工程与证据，同名文件按轮次编号保留（如 `R1-board.jpg`、`R2-board.jpg`）方便前后对照；刷新浏览器也会自动恢复历史轮次与报告。
5. **导出留档**：点击 **「导出 Markdown」** 下载完整工程报告（含 SHA-256 证据索引与模型/工具轨迹），或点 **「导出 JSON 证据包」** 留存机器可读复现数据。

---

### 3. 示例案例交互台（`/examples`）快速体验

点击顶部 **「示例案例 ↗」** 进入 `http://127.0.0.1:8765/examples`：
- 左侧切换三个内置案例（**供电使能 A**、**UART 乱码 B**、**输出纹波 C**），上方实时渲染对应波形图。
- 勾选「离线确定性模式」即可在无网络/无 DSH 下秒跑全流程。
- 推荐完整体验 **案例 B（UART 乱码）**：
  1. 点 **「运行初诊」** → 算出 `PA9_TX` 位宽 `104.00 µs`（约 `9615 baud`），提示读取接收端设置；
  2. 保持默认 `115200`（或改为任意其他值对比），点 **「提交补测并分析」** → 指出速率不匹配，提示仅改接收端复测；
  3. 保持 `9600` + `55 55 55 55`（也可故意改成 `FE 55 55` 验证系统拒绝误判为通过），点 **「提交复测并验收」** → 验收通过，点击「保存本轮报告」即可下载 `.md`。

---

## 三、嘉立创 EDA 双向插件安装与使用指南

### 1. 安装扩展包

1. 获取插件包：位于仓库 `eda_extension/board-agent.eext`（也可在网页首页点击「下载 EDA 扩展」直接下载）。
2. 打开 **嘉立创 EDA 专业版**（推荐 `>= 4.1.0`，已在 `4.1.123` 环境核对接口），进入 **设置 → 扩展管理器 → 导入扩展**，选择 `board-agent.eext`。
3. 在扩展管理器中启用 **Board Agent 首板诊断**，并确认已开启该扩展的 **外部交互权限**（仅与本机 `http://127.0.0.1:8765` 通信，不访问外网、不写入工程）。

### 2. 上行同步：从 EDA 一键导入工程到诊断台

1. 确保本机已运行 `python -X utf8 -m board_agent.web`。
2. 在网页首页点击 **「从 EDA 导入」**，复制生成的 24 位连接码（有效期 3 分钟）。
3. 切到嘉立创 EDA，在顶部菜单 **Board Agent** 中：
   - 点击 **「连接诊断台（一次配对）」**，粘贴连接码；
   - 点击 **「一键同步当前工程（全页原理图 + PCB）」**（多板工程会自动只同步当前活动板，避免跨板冲突），或点击 **「发送当前图页」** 单独发送当前页。
4. 网页自动按 ACK 确认机制接收全部图页并在列表中显示；同一连接码严禁混入另一工程或另一块板。

### 3. 下行联动：从诊断报告反向高亮定位到 EDA

1. 完成诊断后，找到任意包含位号、网络或图元 ID 的疑点卡片。
2. 点击卡片底部的 **「在嘉立创 EDA 中定位高亮」**。
3. 嘉立创 EDA 扩展轮询收到指令后，会自动打开并激活对应原理图页或 PCB，选中可疑器件/网络/走线并缩放居中，同时弹出 Toast 提示疑点摘要；若目标已删或当前打开了其他工程，会明确弹出提示而不误选。

### 4. 插件包重新打包与一致性校验（开发/评委核验）

```powershell
python -X utf8 scripts/build_eext.py          # 重新打包并逐字节校验
python -X utf8 scripts/build_eext.py --check  # 仅做只读一致性校验
```

---

## 四、CLI 命令行复现指南（评委脚本验收首选）

CLI 入口与网页共享同一套解析与波形计算内核，支持 `--offline` 离线确定性复算、`--json` 导出完整机器可读索引、`--out <文件>` 落盘保存。

### 案例 A：TPS54331 供电使能排查

```powershell
# 第 1 轮（缺 EN 读数 → 请求补测 EN）
python -X utf8 -m board_agent examples/A/case.json --offline

# 第 2 轮（补入 EN 读数 → 定位至使能支路）
python -X utf8 -m board_agent examples/A/case.json --add examples/A/followup.json --offline
```

### 案例 B：STM32 UART 乱码三轮闭环

```powershell
# 第 1 轮（分析 PA9_TX 波形 → 104.00 us / 9615 baud）
python -X utf8 -m board_agent examples/B/case.json --offline

# 第 2 轮（补入接收端 115200 baud → 指出失配）
python -X utf8 -m board_agent examples/B/case.json --add examples/B/followup.json --offline

# 第 3 轮（仅改接收端后连续收到 55 → 复测验收通过，并绑定 TX 波形 SHA-256）
python -X utf8 -m board_agent examples/B/case.json --add examples/B/followup.json --add examples/B/retest.json --offline
```

### 案例 C：TPS54331 输出纹波对照

```powershell
# 第 1 轮（算出 20 mVpp 与 80 mVpp，但条件缺失 → 要求先对齐仪器条件）
python -X utf8 -m board_agent examples/C/case.json --offline

# 第 2 轮（补齐匹配测量条件 → 报告 +60.00 mV 变化，布局根因保留待受控对照）
python -X utf8 -m board_agent examples/C/case.json --add examples/C/followup.json --offline
```

> 使用 `--provider openai_compat`、`--provider gemini` 或默认 `--provider dsh`（去掉 `--offline`）即可在 CLI 启用在线模型选择下一项检查。

---

## 五、常见问题排查（FAQ）

| 现象 | 原因与解决方法 |
|---|---|
| 启动网页报错 `No module named PIL` 或 `pymupdf` | 在项目目录执行 `python -m pip install -r requirements-web.txt`。 |
| 网页提示「未使用模型后端，已回退离线模式」 | 本机未配置 DSH 或外部 API Key；这是正常的离线降级行为，可直接在离线模式下验收，或在右上角「模型与后端」配置 API Key。 |
| 上传波形 CSV 提示 `missing_units` 不给数值 | CSV 表头未包含单位后缀；将列名改为如 `time_us,out_mV`（时间支持 `s/ms/us/µs/ns`，数值支持 `V/mV` 或逻辑通道 `tx/rx/logic/d0/ch0`）。 |
| 上传多份设计文件弹出 `CROSS_BOARD_WARNING` | 同轮混入了不同工程或不同板号的设计文件，系统主动禁止跨板联合断言；点「新建诊断」后按单板重新上传即可。 |
| 嘉立创 EDA 插件点击发送提示连接失败 | 确认本机 `python -X utf8 -m board_agent.web` 正在运行、连接码未超 3 分钟有效期，且已在扩展管理器授予该扩展外部交互权限。 |
| 浏览器端口 `8765` 被占用 | 关闭已运行的旧 `board_agent.web` 终端进程后重新启动。 |
