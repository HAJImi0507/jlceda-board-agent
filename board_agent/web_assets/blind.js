/* The benchmark and historical records are deliberately different datasets. */
const blindDesk = (() => {
  let suite, current = 0, step = 0, onlyFailures = false, running = false;
  let tab = "blind", ticket = 0;
  const request = options => post("/api/playback", options);
  const source = key => key === "synthetic" ? "模拟" : "用户记录";
  const grade = item => item.passed ? "通过" : "未通过";

  function statusLine(text, error = false) {
    el("blindStatus").textContent = text;
    el("blindStatus").classList.toggle("error", error);
  }

  function splash(title, message, state) {
    const panel = node("div", undefined, "labIntro " + (state || ""));
    panel.append(studio.icon(state === "empty" ? "folder" : "replay"), node("h3", title), node("p", message));
    el("labBody").replaceChildren(panel);
    el("blindStats").replaceChildren();
    el("blindExport").hidden = el("blindFailures").hidden = true;
  }

  function tabs(which) {
    tab = which;
    ticket++;
    const test = tab === "blind";
    el("blindTab").setAttribute("aria-pressed", String(test));
    el("replayTab").setAttribute("aria-pressed", String(!test));
    el("blindActions").hidden = !test;
    el("replaySelect").hidden = test;
    if (!test) return listRecords();
    if (running) return pending();
    if (suite) return scoreboard();
    splash("把故障线索交给诊断程序", "16 个场景，26 轮材料。隐藏答案后按轮补充证据，检查它能否识别异常、读懂复测，并在材料不足时保留判断。");
    statusLine("使用内置模拟材料。填写相同的题组编号可以复现。");
  }

  function pending() {
    splash("正在逐轮本机复算", "每个场景都从空白记录开始，完成诊断后再核对参考结果。", "running");
    statusLine("可以关闭窗口，计算完成后再查看。");
  }

  function outcome(item) {
    const check = node("span", grade(item), "labTag" + (item.passed ? "" : " labFail"));
    return check;
  }

  async function run() {
    if (running) return;
    const input = el("blindSeed"), raw = input.value.trim();
    if (raw && (!/^\d+$/.test(raw) || Number(raw) > 2147483647)) {
      input.focus();
      return statusLine("请输入 0 至 2147483647 的整数，或留空随机生成。", true);
    }
    running = true;
    el("blindRun").disabled = input.disabled = true;
    pending();
    try {
      suite = await request({action:"run", seed:raw ? Number(raw) : null});
      onlyFailures = false;
      current = step = 0;
      if (tab === "blind") scoreboard();
    } catch (err) {
      if (tab === "blind") {
        if (suite) scoreboard();
        else splash("本次未完成", err.message, "empty");
        statusLine("请检查示例素材后重试。", true);
      }
    } finally {
      running = false;
      el("blindRun").disabled = input.disabled = false;
    }
  }

  function columns() {
    const panel = node("div", undefined, "labGrid");
    const list = node("div", undefined, "labList"), detail = node("div", undefined, "labDetail");
    list.setAttribute("aria-label", tab === "blind" ? "场景列表" : "历史轮次");
    panel.append(list, detail);
    el("labBody").replaceChildren(panel);
    return [list, detail];
  }
  function revealSelection() {
    const chosen = el("labBody").querySelector('.labItem[aria-pressed="true"]');
    if (chosen) chosen.scrollIntoView({block:"nearest", inline:"nearest"});
  }

  function cardTitle(item, selected, action) {
    const b = button(undefined, action, "labItem");
    b.setAttribute("aria-pressed", String(selected));
    b.append(node("code", String(item.number ?? item.round).padStart(2, "0")),
      node("span", item.title));
    if (item.passed !== undefined) b.append(outcome(item));
    return b;
  }

  function scoreboard() {
    const {stats, items, seed} = suite;
    el("blindRun").textContent = el("blindSeed").value.trim() ? "按编号复测" : "随机再测";
    const score = node("div", undefined, "labMeters");
    for (const [label,n,total] of [["场景通过",stats.passed,stats.total],["轮次通过",stats.passed_rounds,stats.rounds],
      ["对照通过",stats.passed_controls,stats.controls],["提前确认",stats.premature,stats.guarded_rounds]]) {
      const block = node("div"), value = node("b", String(n));
      if (label === "提前确认" ? n : n < total) block.className = "attention";
      value.append(node("small", " / " + total));
      block.append(node("small", label),value);
      score.append(block);
    }
    el("blindStats").replaceChildren(score);
    statusLine(suite.suite + " · 题组 " + seed + "　首轮通过 " + stats.first_pass + "/" + stats.total +
      "　补测 " + stats.supplements + " 轮　仅反映模拟用例");
    el("blindExport").hidden = false;
    el("blindFailures").hidden = stats.total === stats.passed;
    el("blindFailures").setAttribute("aria-pressed", String(onlyFailures));
    el("blindFailures").textContent = onlyFailures ? "显示全部" : "只看未通过";
    const [list, detail] = columns();
    function select(index) {
      current = index;
      step = 0;
      for (const b of list.children) b.setAttribute("aria-pressed", String(+b.dataset.index === current));
      showTest(detail, items[current]);
      revealSelection();
    }
    for (const [index,item] of items.entries()) {
      if (onlyFailures && item.passed) continue;
      const b = cardTitle(item, current === index, () => select(index));
      b.dataset.index = index;
      list.append(b);
    }
    if (!list.querySelector('[aria-pressed="true"]')) select(+list.firstElementChild.dataset.index);
    else showTest(detail, items[current]);
    revealSelection();
  }

  function inputInfo(row) {
    const info = node("div", undefined, "labInput");
    info.append(node("strong", "当轮输入"), node("p", row.prompt || "仅提供附件"));
    if (row.materials.length) {
      const bar = node("div", undefined, "labFiles");
      for (const m of row.materials) bar.append(node("span", m));
      info.append(bar);
    }
    return info;
  }
  function verdict(row, tag) {
    const block = node("div", undefined, "labVerdict");
    block.append(node("small", tag + " · " + (statusLabels[row.status] || row.status || "记录")),
      node("h3", row.title), node("p", row.summary.replace(/^【[^】]+】/, "")));
    if (row.evidence.length) {
      const cites = node("div", undefined, "labFiles");
      for (const ref of row.evidence) {
        const item = node("code", ref.id);
        item.title = ref.name;
        item.setAttribute("aria-label", ref.id + " " + ref.name);
        cites.append(item);
      }
      block.append(cites);
    }
    if (row.next) {
      const hint = node("div", undefined, "labCheck");
      hint.append(node("strong", "优先检查"), node("span", row.next));
      block.append(hint);
    }
    return block;
  }

  function showTest(detail,item) {
    const row = item.rounds[step];
    const top = node("div", undefined, "labRow");
    top.append(node("h3", item.title), node("small", item.control ? "对照场景" : "故障场景", "labFine"));
    const steps = node("div", undefined, "labSteps");
    for (const [i,round] of item.rounds.entries()) {
      const b = button("第 " + (i+1) + " 轮", () => { step = i; showTest(detail,item); });
      b.setAttribute("aria-pressed", String(step === i));
      if (!round.passed) b.classList.add("labFail");
      steps.append(b);
    }
    const check = node("details", undefined, "labReference");
    const title = node("summary");
    title.append(outcome(row), node("span", "参考判据与核对结果"));
    check.open = !row.passed;
    check.append(title, node("p", row.reference));
    if (row.failures.length) check.append(node("p", row.failures.join("、"), "error"));
    const header = node("div", undefined, "testHeading");
    header.append(top, steps);
    detail.replaceChildren(header, inputInfo(row), check, verdict(row, "本机判断"));
    detail.scrollTop = 0;
  }

  async function listRecords() {
    const id = ++ticket, select = el("replaySelect");
    select.replaceChildren();
    splash("正在读取历史诊断", "只读取本机项目记录。", "running");
    statusLine("诊断回放不参与模拟盲测评分。");
    try {
      const data = await getJson("/api/sessions");
      if (id !== ticket) return;
      if (sessionId && rounds && !data.sessions.some(s => s.id === sessionId)) {
        select.append(new Option("当前诊断", sessionId));
      }
      for (const s of data.sessions) {
        const time = new Date(s.updated*1000).toLocaleString("zh-CN",{hour12:false});
        const title = s.summary.replace(/^【[^】]+】/,"").slice(0,54);
        select.append(new Option(source(s.source) + " · " + time + " · " + title, s.id));
      }
      if (!select.options.length) {
        select.hidden = true;
        return splash("还没有可回放的诊断", "完成一轮诊断后，再来查看输入、原报告和本机复算结果。", "empty");
      }
      if (sessionId && rounds && [...select.options].some(o => o.value === sessionId)) select.value = sessionId;
      await loadHistory(select.value);
    } catch (err) {
      if (id === ticket) splash("未能读取诊断", err.message, "empty");
    }
  }

  async function loadHistory(sid) {
    const id = ++ticket;
    splash("正在读取诊断轮次", "不会切换当前项目或清空草稿。", "running");
    try {
      const data = await request({action:"history", session_id:sid});
      if (id !== ticket) return;
      if (!data.rounds?.length) return splash("暂无存档", "请选择其他诊断。", "empty");
      statusLine(source(data.source) + " · 共 " + data.rounds.length + " 轮　仅供复盘，不计入模拟盲测。");
      const [list, detail] = columns();
      const show = row => {
        for (const b of list.children) b.setAttribute("aria-pressed", String(+b.dataset.round === row.round));
        const top = node("div", undefined, "labRow");
        const repeat = button("按当轮材料复算", async () => {
          repeat.disabled = true;
          note.textContent = "正在核对原件并复算…";
          try {
            const again = await request({action:"repeat", session_id:sid, round:row.round});
            if (id !== ticket || !repeat.isConnected) return;
            const delta = again.differences;
            note.textContent = (again.legacy ? "从旧版证据索引重建。" : "") + "已核对 " + again.verified_files + " 份原件 · " + again.readings + " 条读数。" +
              (delta.length ? "存在差异的项目为 " + delta.join("、") + "。" : "五项对照内容均一致。") +
              (again.heading_changed ? "报告分类前缀有变化。" : "");
            note.classList.toggle("attention", !!delta.length);
            columns.replaceChildren(original, verdict(again.current, "本机重新计算"));
            columns.classList.add("labCompare");
            repeat.textContent = "重新复算";
          } catch (err) {
            note.textContent = err.message;
            note.classList.add("attention");
            columns.replaceChildren(original);
            columns.classList.remove("labCompare");
          } finally { repeat.disabled = false; }
        }, "primary");
        repeat.id = "repeatRound";
        repeat.disabled = !!row.reason;
        const note = node("p", row.reason || (row.legacy ? "使用旧版证据索引和当轮设置复算，原报告保持不变。" :
          "按当轮保留的原件和读数进行离线复算，原报告保持不变。"), "labFine");
        note.id = "repeatNote";
        note.setAttribute("role", "status");
        const engine = row.engine === "offline" ? "本机" : row.engine === "scoped_model" ? "模型限读" : "联合诊断";
        const original = verdict(row, "原报告 · " + engine), columns = node("div");
        columns.append(original);
        top.append(node("h3", "第 " + row.round + " 轮"),repeat);
        detail.replaceChildren(top, inputInfo(row), note, columns);
        detail.scrollTop = 0;
        revealSelection();
      };
      for (const row of data.rounds) {
        const b = cardTitle(row, false, () => show(row));
        b.dataset.round = row.round;
        list.append(b);
      }
      show(data.rounds.at(-1));
      revealSelection();
    } catch (err) {
      if (id === ticket) splash("无法读取这份存档", err.message, "empty");
    }
  }

  function exportReport() {
    if (!suite || tab !== "blind") return;
    const {seed,stats,items} = suite;
    const text = ["# Board Agent 模拟盲测", "", "题组 " + suite.suite + " / " + seed,
      "", "本机离线执行。诊断输入不含题目标签或评分参考。以下数字仅适用于这些模拟样本。", "",
      "首轮判据通过 " + stats.first_pass + " / " + stats.total + "，按预置流程补测 " + stats.supplements + " 轮。", "",
      "| 场景通过 | 轮次通过 | 对照通过 | 提前确认 / 不应确认 |", "| --- | --- | --- | --- |",
      "| " + [stats.passed+"/"+stats.total, stats.passed_rounds+"/"+stats.rounds,
        stats.passed_controls+"/"+stats.controls, stats.premature+"/"+stats.guarded_rounds].join(" | ") + " |"];
    for (const item of items) {
      text.push("", "## " + item.number + "　" + item.title + " · " + grade(item));
      for (const row of item.rounds) {
        text.push("", "### 第 " + row.round + " 轮 · " + grade(row), "", row.prompt, "",
          "材料　" + (row.materials.join("、") || "仅描述"), "", "判断　" + row.title, "", row.summary, "",
          "引用　" + (row.evidence.map(e => e.id + " " + e.name).join("、") || "暂无"), "",
          "参考　" + row.reference, "");
        if (row.failures.length) text.push("偏差　" + row.failures.join("、"), "");
      }
    }
    download("Board-Agent-盲测-" + suite.suite + "-" + seed + ".md", text.join("\n"), "text/markdown;charset=utf-8");
  }

  function start() {
    el("openBlind").onclick = () => {
      if (busy || receiving) return;
      el("blindDialog").showModal();
      tabs("blind");
    };
    el("blindTab").onclick = () => tabs("blind");
    el("replayTab").onclick = () => tabs("replay");
    el("replaySelect").onchange = e => loadHistory(e.target.value);
    el("blindRun").onclick = run;
    window.addEventListener("resize", () => {
      if (el("blindDialog").open) requestAnimationFrame(revealSelection);
    });
    el("blindSeed").oninput = () => {
      if (suite) el("blindRun").textContent = el("blindSeed").value.trim() ? "按编号复测" : "随机再测";
    };
    el("blindSeed").onkeydown = e => { if (e.key === "Enter" && !e.isComposing) { e.preventDefault(); run(); } };
    el("blindExport").onclick = exportReport;
    el("blindFailures").onclick = () => { onlyFailures = !onlyFailures; scoreboard(); };
    el("blindDialog").addEventListener("close", () => {
      ticket++;
      el("labBody").replaceChildren();
      el("replaySelect").replaceChildren();
    });
  }
  return {start};
})();
