# 首板故障反推与软硬物理联合诊断 Agent

输入一份嘉立创EDA专业版导出的 `.epro`、故障描述和测量文件，程序核对所选板的焊盘与网络，计算波形特征，调用 DeepSeek Harness 从适用于当前证据的检查项中选出下一步。补测后再次运行同一案例，可得到更新后的判断。软件自测用真实工程及明确标记的模拟数据。

## 运行串口示例

在包含本 README 的目录打开 PowerShell。使用 Python 3.11 或更高版本，无第三方 Python 依赖。默认调用已经配置模型的 DSH headless。程序按 `BOARD_AGENT_DSH`、PATH、本机桌面版启动器 `C:/dsh/resources/runtime/cli/bin/dsh.cmd` 的顺序寻找入口。只复算结果可添加 `--offline`。

```powershell
python -X utf8 -m board_agent examples/B/case.json
python -X utf8 -m board_agent examples/B/case.json --add examples/B/followup.json
python -X utf8 -m board_agent examples/B/case.json --add examples/B/followup.json --add examples/B/retest.json
```

第一轮在 H4-15 的 `PA9_TX` 波形中找到约 104 µs 的位宽，并请求接收设置。第二轮收到 115200 baud 的设置，指出它与发送速率不一致，并要求改回发送速率复测。第三轮读取只改变接收端后连续收到 `55` 的模拟记录，完成这个软件案例。旧测量与旧配置保存在各自的输入文件中。追加文件按命令行顺序应用，同名字段采用最近一次提供的值。

## 另外两个案例

| 案例 | 运行命令 | 补测内容与预期结果 |
|---|---|---|
| A · 供电使能 | `python -X utf8 -m board_agent examples/A/case.json` | 初诊缺少 EN。追加 `--add examples/A/followup.json` 后，结合 U3-2、R7-1 和 F1-2 的读数，把排查范围收窄到使能支路。阈值为示例案例的筛查参数。 |
| C · 输出纹波 | `python -X utf8 -m board_agent examples/C/case.json` | 在 C5 两端算出两段波形分别为 20 和 80 mVpp。追加 `--add examples/C/followup.json` 后，在给定的匹配测量条件下报告 +60 mV 的变化。布局根因仍需额外的受控对照。 |

三个案例的初诊、补测报告保存在各自的 `examples` 子目录，B 另有复测报告。运行时默认打印 Markdown。用 `--out 我的报告.md` 保存结果，或用 `--json --out 证据.json` 导出完整索引，包含工程及波形 SHA-256、原理图路径、PCB 对象 ID 和选窗信息。模型生成的选择理由在不同运行间可能有差异。

## 接入自己的文件

1. 复制最接近的案例目录，修改 `case.json` 的 `id`、`kind`、`symptom`、`project`、`board` 和 `points`。工程路径相对于案例文件；板名必须与工程树一致。测点写为位号与焊盘号，例如 `["H4","15"]`。每种任务识别的测量名见对应示例。
2. 给全部输入声明来源。模拟用 `synthetic`，实测用 `measured`。提交补测时，案例编号和来源必须匹配。实测复现应另存一份案例，把所有示例测量替换成真实文件与配置。
3. 在 `captures` 中声明 CSV 文件、时间列、数值列、单位、测点与分析窗口。CSV 使用 UTF-8、逗号分隔、严格递增的时间。时间支持 s、ms、us，电压支持 V、mV，UART 支持 0/1 逻辑列。窗口含两个端点，数值与时间列使用相同单位。UART 模板用于已知 0x55、8N1 的测试帧。
4. 每次新测量写到单独的补测 JSON，按示例添加 `captures` 或 `notes`。各 CSV 相对于声明它的 JSON。证据不足时保存本轮报告，按建议补测后追加文件重跑。
5. 默认运行会将现象、映射、计算摘要与补测配置交给本机 DSH 配置的模型。原始工程和 CSV 留在本机。模型请求失败会返回错误；需要仅用规则时显式选择 `--offline`。

## 工程与验证范围

示例使用 `参考工程/TPS54331-DCDC` 和 `参考工程/STM32F103C8T6-Pro` 中已下载的两份工程。另行获取时，在工程编辑器里使用“文件 → 另存为 → 工程另存为（本地）”，选 epro（V2格式），并把案例的 `project` 改为实际文件名。硬件设计归原作者，来源见[降压板项目](https://oshwhub.com/sensensen123/dcdc)与[串口板项目](https://oshwhub.com/dcolaniaxcmn/stm32f103c8t6-zui-xiao-xi-tong-ban-pro)。

当前读取本地 .epro 的工程索引和 PCB 设计数据，按板核对原理图页存在，并从 PCB 提取焊盘网络、同网直线走线及过孔对象 ID。原理图独立网表交叉检查、.eprj3 的 CLI 适配、板照关联和实板验收留待后续。模型参与补测选择，数值计算、证据引用、UART 复测结束条件由 Python 执行。DeepSeek Harness 是运行宿主，具体模型由本机配置决定。[DSH headless 使用说明](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/bundle/headless/README.zh.md)

```powershell
python -X utf8 -m unittest -v
```

#嘉立创EDA AI生态热身赛
