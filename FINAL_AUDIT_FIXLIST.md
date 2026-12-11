# Antigravity × Codex 终审结论与最小返修清单

> **终审结论：退回修改（暂不放行参赛提交）**
> **审查基础**：WorkBuddy 第一轮全量实现（本地实跑 `python -X utf8 -m unittest -v` 共 96 项全部通过，`eda_extension/board-agent.eext` 与源码逐字节一致）。
> **审查方式**：Antigravity (Gemini) 逐行源码审查 + 本地实跑验证，联合 Codex (`gpt-6.2-astra`, high 深度，复用初审会话 `codex:01a262b0-9913-7b02-adb1-7686e74d66b8`) 独立探针复测，所有结论均已回代码交叉核实。

---

## 一、肯定已达标的改进

- 统一 `BoardIR` 解析内核已支持 `.epro`/`.epro2`/`.eprj3`/`.esch2`/`.epcb2`，且 TPS54331 双 `-` 位号（`e228-1/GND` vs `e240-1/VOUT`）不再静默覆盖。
- 单 `DOCHEAD` 块内的 `ticket` 排序、空串/`null`/空 body 删除与 `DELETE_DOC` 已实现；CLI 通过 `model_driver.cjs` 显式传 `tools: []` 实现宿主工具硬隔离。
- 6 个只读硬件工具、多 Provider 架构、SSE 进度流、Session 持久化目录、EDA 插件 0.2.0 与自动打包校验脚本 `scripts/build_eext.py` 骨架均已就位。
- Case B 在 CLI、`/examples`、首页 `/` 均能正确算出 **104.00 µs / 9615 baud**。

---

## 二、Blocker 级缺陷（必须全部修复才可放行）

### B1. 首页默认 `auto` 模式永远退回离线，且多轮追问会丢失首轮全部证据 `[共同核实]`
- **现象与位置**：
  1. `board_agent/intake.py:349-358`：`resolve_provider("auto")` 直接调用 `providers.build("auto")`，而 `build()` 没有 `"auto"` 分支，必抛 `ProviderError` 后返回 `None`，导致默认 `auto` 永远走 `offline`，即便本机已配置 DSH 或 API Key。
  2. `board_agent/web_assets/intake.js:336-352` + `board_agent/intake.py:376-390`：前端在请求发出前就把 SHA 加入 `sent` 并从第 2 轮起只传增量附件；但后端 `review()` 只对本次请求里的 `files` 调用 `prepare()`，**从未从 `session` 恢复前几轮的工程、照片和波形**！导致第 2 轮补测只剩 `E0` 描述，且第 1 轮失败后重试会跳过全部附件。
  3. `board_agent/web_assets/intake.js:399`：刷新页面只读取了 `sessionId`，未调用 `GET /api/session/<id>` 恢复历史记录。
  4. `board_agent/__main__.py:80-117` `[Codex 发现·AGY 复核]`：同文件内先处理 `notes` 再处理 `captures`，当 `retest` 与 `tx` 在同一 JSON 中时，`retest_binding["sha256"]` 变成 `None` 却返回 `complete`。
- **最小修复**：
  - `resolve_provider("auto")` 按优先级实际探测 `dsh` / `openai_compat` / `gemini`，仅全部不可用时回退 `offline` 并返回明确原因；`_finish()` 增加对非 dict / `model_trace: null` 和 `TimeoutExpired` 的防御归一化。
  - `intake.py` 在 `review()` 中从 `session` 合并历史轮次有效附件与前轮摘要再执行 `prepare()`；前端仅在 SSE `result` 成功返回后才将 SHA 加入 `sent`，并在刷新时按 `sessionId` 调用 `/api/session/<id>` 恢复历史。
  - `__main__.py` 改为先处理 `captures` 再处理 `notes`，绑定 `retest` 时若对应 `capture_sha` 为空则不得判定 `complete`。

### B2. 自主 ROI 裁剪图模型完全“看不见”，且一旦引用就会被后端校验拦截 `[共同核实]`
- **现象与位置**：
  - `board_agent/agent.py:113,138-151` + `board_agent/tools.py:359-375` + `board_agent/intake.py:390,423-432`：
  - `agent.py:113` 在工具循环开始前快照了 `ids = store.ids()`，`intake.py:390` 在循环前快照了 `cards = evidence_store.cards()`。
  - 模型调用 `inspect_image_roi` 生成 `E1-ROI-1` 后：① 各 Provider 只把工具结果作为纯文本发回，**从未把裁剪后的 JPEG 像素作为视觉输入传给下一轮**；② 模型一旦在报告里引用 `E1-ROI-1`，`_finish()` 用旧 `ids` 校验会直接报“引用了本轮不存在的证据”；③ 导出的证据索引也缺失该 ROI。
- **最小修复**：
  - 在 `agent.py` 中：每次工具返回新生成的图像证据（`evidence_id` 在 `store` 且 `kind == "image"`）时，立即把该图作为带 ID 标注的视觉消息（`role: "user"` 或 Provider 原生图像块）注入下一轮上下文；校验时使用 `store.ids()` 最新集合；`intake.py` 在 `retry_once` 完成后再取 `cards = evidence_store.cards()`。

### B3. 跨板证据仍能绕过隔离，且报告校验放行“无实测的 confirmed”与错位对象 `[共同核实]`
- **现象与位置**：
  1. `board_agent/web_assets/intake.js:180-186,336-349` + `board_agent/intake.py:236-240`：插件配对明明传了 `identity`（`projectUuid`/`boardName`/`documentUuid`），浏览器收到后却丢弃，上传 `/api/review` 时不带 `meta`，`intake.py:238` 也未向 `parse_files()` 传 `meta`。不同来源散页全部落入 `(None, None)`，导致 `cross_board == False`。
  2. `board_agent/eda_pair.py:104-108` `[Codex 发现·AGY 复核]`：只拦截 `projectUuid` 不同，未拦截同工程不同 `boardName`。
  3. `board_agent/report.py:40-60,92-96,138-143`：只分别检查 `ref` 和 `net` 是否“在全工程存在”，不验证二者及 `pin`/`document_uuid`/`object_ids` 是否属于同一板同一对象；只引用设计文件 `E1`（无实测/波形/复测）就能标 `confirmed`；当全部候选从 `confirmed` 降级为 `hypothesis` 后，顶层 `conclusion_status` 仍可保持 `confirmed`。
- **最小修复**：
  - 浏览器保存并透传每个 EDA 图页的 `identity`，`intake.py` 传入 `eda_parser.parse_files(design_files, meta)`；无板级身份的散页默认按独立来源标记，禁止跨未知来源做原理图↔PCB 自动联合断言。
  - `report.py` 校验 `location` 时，在 `ir` 上核验 `(board, document_uuid, ref, pin, net, object_ids)` 的同板一致性；`confirmed` 必须引用至少一项非 `E0` 且非纯静态设计文件的实测/对照/复测证据；顶层 `conclusion_status` 由后端按校验后的候选状态自动推导（无 `confirmed` 候选则不得为 `confirmed`）。

### B4. EDA 双向插件存在漏页、PCB 错调原理图接口、漏 `await` 及桥接死循环 `[共同核实]`
- **现象与位置**：
  1. `board_agent/web_assets/intake.js:186-188`：收到第 1 页且当时 `remaining == 0` 就直接 `return` 停止轮询，而 EDA 扩展的「一键同步整板」此时可能正在打开并发送第 2 页。
  2. `board_agent/web_assets/intake.js:197-201`：下发 `/api/eda/locate` 时**漏传 `documentType`**，导致 `eda_extension/dist/index.js:195`（`command.documentType === 3 ? pcb : sch`）定位 PCB 器件时永远错误调用 `eda.sch_SelectControl`！
  3. `eda_extension/dist/index.js:198,204`：对照本机 `easyeda-api` 规范，`PCB_SelectControl.clearSelected()`、`PCB_SelectControl.doCrossProbeSelect()`、`SCH_SelectControl.doCrossProbeSelect()` 均返回 `Promise<boolean>`，脚本漏写 `await`，导致未选中时 `Promise` 对象仍被判真并误报“已定位”。
  4. `board_agent/eda_bridge.py:19-31`：`pairing_documents()` 循环调用 `pair("receive")` 却**从未调用 `pair("ack")`**，当队列中 >= 2 页时无限死循环。
- **最小修复**：
  - `eda_pair.py` 与插件同步增加批次完成标记（或持续轮询直至配对过期/手动断开，不因瞬时 `remaining == 0` 提前退出）。
  - 由后端结合 `ir` 补全 `documentType`、`documentUuid` 与 `objectIds`，前端一并透传。
  - `eda_extension/dist/index.js` 对 `clearSelected()` 与 `doCrossProbeSelect()` 补齐 `await`，并重新运行 `scripts/build_eext.py` 打包同步 `.eext`。
  - `eda_bridge.py:pairing_documents()` 每次 `receive` 后调用 `pair("ack", {"code": code, "ids": [result["id"]]})`。

### B5. 新引入的宿主命令执行与 API Key 外泄/落盘安全漏洞 `[Codex 发现·AGY 复核]`
- **现象与位置**：
  1. `board_agent/providers.py:258-259` + `web.py:255,274`：HTTP 请求的 `provider_config` 直接传入 `build("dsh", config)`，允许请求体指定 `config.executable` 并被 `subprocess.run([self.executable, ...])` 执行任意本机可执行程序！
  2. `board_agent/providers.py:79-80,112-113`：请求只传自定义 `base` 不传 `key` 时，会把服务器环境变量 `BOARD_AGENT_API_KEY` 发给请求指定的任意地址。
  3. `board_agent/providers.py:167-169` `[AGY 发现]`：Gemini API Key 拼在 URL `?key=...` 中，连接异常时易随 `URLError` 进入错误响应与 `session.json`；且上游 HTTP 错误正文未脱敏即写入 `session.json`。
- **最小修复**：
  - `build("dsh")` 禁止接受来自 HTTP 请求的 `executable`，仅读取服务端环境变量 `BOARD_AGENT_DSH` / `PATH` / 固定回退路径。
  - `OpenAICompatProvider` 当用户提供自定义 `base` 且与环境变量 `BOARD_AGENT_API_BASE` 不同时，绝不回落复用环境变量 `BOARD_AGENT_API_KEY`。
  - `GeminiProvider` 改用 HTTP Header `x-goog-api-key` 传密钥，禁止放入 URL；对所有写入响应和 `session.json` 的错误信息做密钥脱敏。

### B6. 工程回放与电气解析的核心 Bug `[Codex 发现·AGY 复核]`
- **现象与位置**：
  1. `board_agent/eda_parser.py:373-426`：同一文档 UUID 出现多个 `DOCHEAD` 块时未合并状态，后块删除走线不会移除前块旧线；且若记录头含 `"ticket": null` 会触发排序 `TypeError`。
  2. `board_agent/eda_parser.py:649-670`：`PAD_NET` 出现在 `COMPONENT` 记录之前时焊盘表为空（缺少两遍扫描）。
  3. `board_agent/eda_parser.py:807-829,924-945`：多段折线远端引脚网络传递不完整；且用 PCB 焊盘网名直接覆盖并清除原理图 `unresolved_pins`，掩盖原理图断线证据。
  4. `board_agent/eda_parser.py:446-455`：复合变换顺序为先镜像后旋转，与嘉立创官方原理图元件格式（先旋转后镜像）相反；且未兼容 `positionX/Y` 及多符号流的各自 UUID 映射。
  5. `board_agent/tools.py:91`：`entry["ambiguous"] = len(self.ir.find(comp.ref)) > 1` 把同时出现在原理图与 PCB 的同一正常器件（如 `H4`）全都误报为 `ambiguous: True`！
- **最小修复**：
  - `_read_v3` 按 `uuid` 归并全部 `DOCHEAD` 块再按 `(ticket or 0, order)` 统一回放；V2/V3 建图均采用两遍扫描（先建 `components`，再挂 `PAD_NET`/`ATTR`）；折线网络用并查集逐段连通两端；PCB 推断网名单独存为 `pcb_inferred_pins`，绝不抹除原理图 `unresolved_pins`。
  - 修正复合变换顺序并增加 `(rotation=90, mirror=True)` 复合测试；`ambiguous` 改为**同板同域（SCH 内或 PCB 内）出现多个对象**才为 `True`。

### B7. 仓库尚未形成可独立复现的干净提交 `[共同核实]`
- 当前 `HEAD` 仍是旧版 `34e9431`，所有新版模块、前端、插件、测试与参考工程都处于 untracked 状态；且 `README.md:94` 写 94 项测试（实际 96 项），`README.md:5,96` 宣称“三端同一套规则与测点”与现状不符。
- **最小修复**：修完上述缺陷后，统一对齐 `README.md` 与实际能力（明确首页如何支持测点/案例或让首页支持导入 `case.json`），把所有交付代码与必要夹具整理提交，并在干净目录复测通过。

---

## 三、强烈建议同步修复的 High / Medium 项

1. **固件解析误报**（`tools.py:269-319`）`[Codex 发现·AGY 复核]`：先剔除 `//` 与 `/* */` 注释再提波特率；绑定 `HAL_GPIO_Init(GPIOx, ...)` 对应端口而非前后 400 字符盲搜；网名匹配用词边界避免 `PA1` 命中 `PA10`。
2. **单位与去耦准确性**（`eda_parser.py:1080-1246`）`[Codex 发现·AGY 复核]`：单位为 `unknown` 时禁止按 `400 mil` 硬阈值判 `far`；去耦电容需确认非 DNP 且另一端接地；区分 `straight_total` 与 `arc_total`，修正 `layer_transitions` 口径。
3. **波形解码与 `/examples` 模式一致性**（`web.py:85-93`、`evidence.py`、`offline.py:125-184`）`[共同核实]`：`run_case` 尊重所选 `mode` 并在运行时 DSH 失败时优雅降级；`capture()` 复用 GB18030/分隔符探测；UART 校验帧前空闲时长；`offline.py` 正确识别多组电压纹波对照分支。
4. **并发锁与解包预算**（`web.py:25-35`、`intake.py:79-97`、`agent.py:122-154`）`[Codex 发现·AGY 复核]`：新请求先分配独立 `session_id` 再加锁并回收空闲锁；`.epro/.epro2` 内部解压共享 48 MiB 预算；`agent.py` 同时限制单轮最大工具调用总数（如 12 次）。

---

## 四、放行前 5 条必过实测验收（回归测试必须新增）

1. **Case B 多轮会话闭环**：首页上传 STM32 `.epro` + `tx.csv` → 第 2 轮**不重传任何文件**仅输入补测文字，后端仍能访问第 1 轮工程与波形且不丢失证据；第 1 轮模拟失败后重试仍携带全部附件。
2. **ROI 视觉闭环**：脚本化模型调用 `inspect_image_roi` 生成 `E1-ROI-1` → 断言下一轮发给 Provider 的消息包含该 ROI 图像数据 → 模型引用 `E1-ROI-1` 的报告通过 `report.validate()` 且出现在导出证据索引中。
3. **跨板与防伪造防线**：不同板散页/插件数据触发 `CROSS_BOARD_WARNING`；引用不同板的 `ref`/`net` 或仅引用 `E1` 设计文件标 `confirmed` 的报告被后端拦截或降级，且顶层 `conclusion_status` 同步降级。
4. **工程回放与插件闭环**：同 UUID 双 `DOCHEAD` 跨块删除线、`PAD_NET` 先于 `COMPONENT`、`(rotation=90, mirror=True)` 复合变换、普通双域元件 `H4` `ambiguous==False`、`eda_bridge.pairing_documents` 2 页不死循环、定位指令带 `documentType` 且扩展 `await` 所有异步选择 API。
5. **安全防线**：HTTP 请求传 `provider_config.executable` 被拒绝；自定义 `base` 不泄露服务器 `BOARD_AGENT_API_KEY`；Gemini 使用 header 传 Key 不出现在 URL 或错误日志中。
