"use strict";

/* One task at a time. A suggested branch explains what to check next.
   It never writes to report status or sets a retest result. */
const guidance = (() => {
  const guides = new Map();
  let current = 0, index = 0;
  const titles = {voltage:"测量电压", resistance:"测量阻值", current:"测量电流", continuity:"核对通断",
    uart_config:"核对接收端", uart_rx:"记录接收字节", sw_retest:"受控复测", other:"记录观察"};
  const label = action => action.label || titles[action.metric] || "记录观察";
  function reset() {
    guides.clear();
    current = index = 0;
    el("guideTab").hidden = true;
    el("guidePanel").replaceChildren();
    if (!el("guidePanel").hidden) studio.panel(true, "files", false);
  }
  function register(round, report, evidence, section) {
    const inputs = section.querySelectorAll("li input");
    const tasks = report.checks.map((check, i) => ({
      check, input:inputs[i], action:fieldDesk.action(check), round, report, evidence
    }));
    guides.set(round, tasks);
    current = round;
    index = Math.max(0, tasks.findIndex(task => !task.input.checked));
    el("guideTab").hidden = !tasks.length;
    if (!el("guidePanel").hidden) render();
  }
  function open(round = current, pos) {
    if (!guides.has(round) || busy) return;
    if (round !== current) index = 0;
    current = round;
    if (pos !== undefined) index = pos;
    studio.panel(true, "guide");
    el("guidePanel").parentElement.scrollTop = 0;
  }
  function reading(task) {
    return measurements.filter(m => m.check_id === task.check.id && m.check_round === task.round && !m.stale_reason).at(-1);
  }
  function interpret(task, m) {
    if (!m || m.stale_reason) return null;
    const outcome = (heading, detail, variant = "", branch = "") => ({heading, detail, variant, branch});
    const check = task?.check;
    const yes = check?.expected_if_true, no = check?.expected_if_false;
    if (m.reference && units[m.metric] && Number.isFinite(m.value)) {
      const {low, high, unit} = m.reference;
      const inside = m.value >= low && m.value <= high;
      return outcome(inside ? "在参考范围内" : m.value < low ? "低于下限" : "高于上限",
        "读数 " + m.value + " " + unit + " · 你的参考范围 " + low + " 至 " + high + " " + unit +
        (inside ? "。请按检查条件继续核对。" : "。请先核对测点、量程与工况，再复测。"), inside ? "pass" : "warn");
    }
    if (!task) return null;
    if (task.action.rule === "twoPads" && m.metric === "continuity" &&
        m.point === task.action.point && ["开路","导通"].includes(m.value)) {
      const open = m.value === "开路";
      return outcome(open ? "读数支持开路假设" : "两焊盘已导通", open ? yes : no,
        open ? "warn" : "pass", open ? "yes" : "no");
    }
    if (check.id === "check_receiver" && m.metric === "uart_config" && m.receiver_baud > 0 &&
        m.point === task.action.point) {
      const sources = (task.report.diagnostic?.signals || []).filter(w => check.evidence?.includes(w.id) && w.task === "uart");
      const baud = sources.length === 1 && Number(sources[0].readings?.find(r => r.unit === "baud")?.value);
      if (baud > 0) {
        const delta = Math.abs(m.receiver_baud / baud - 1);
        return outcome("收发速率相差 " + (delta * 100).toFixed(1) + "%",
          "TX 约 " + baud + " baud，RX " + m.receiver_baud + " baud。" +
          (delta > .05 ? "优先核对接收端配置和时钟，再用同一段 TX 做单变量复测。" : "速率接近，接着核对帧格式、电平和接线。"),
          delta > .05 ? "warn" : "pass", delta > .05 ? "yes" : "no");
      }
    }
    if (m.check_answer && !["sw_retest","uart_rx"].includes(m.metric)) return outcome("按你的观察继续", m.check_answer === "yes" ? yes : no, "", m.check_answer);
    if (m.metric === "sw_retest") {
      if (!m.passed) return outcome("尚未确认恢复", "保留本次失败记录，核对实际固件、工况及其他可能原因。", "warn");
      if (!m.only_target_changed || !m.capture_sha256) return outcome("缺少受控对照", "核对单变量条件并绑定本次复测波形后再提交。", "warn");
      return outcome("待分析复核", "已记录你的观察。提交后将核对前后波形和验收条件。");
    }
    if (m.metric === "uart_rx" && m.kind === "retest") {
      return outcome("待分析复核", m.capture_sha256 && m.only_receiver_changed
        ? "发送本轮，对照原始 TX 字节与接收记录。" : "若需确认速率失配，请绑定原始 TX 并核对是否仅改接收端。");
    }
    return outcome("已记录观察", "可按下方两种结果继续检查，或发送本轮重新分析。");
  }
  function resultBox(decision) {
    const card = node("div", undefined, "stepResult " + decision.variant);
    card.append(node("strong", decision.heading), node("span", decision.detail));
    return card;
  }
  function targets(task) {
    const {check, report} = task;
    const wanted = (check.instruction + " " + (task.action.point || "")).toUpperCase();
    const results = new Map();
    for (const h of report.hypotheses || []) {
      const loc = h.location || {};
      const name = loc.ref || loc.net;
      if (!name) continue;
      const exact = wanted.split(/[^A-Z0-9_$]+/).includes(name.toUpperCase());
      const related = h.evidence?.some(e => e !== "E0" && check.evidence?.includes(e));
      if (!exact && !related) continue;
      if (!results.has(name)) results.set(name, {h, name, exact});
    }
    return [...results.values()].sort((a,b) => Number(b.exact) - Number(a.exact)).slice(0, 3);
  }
  function locationRow(task) {
    const row = node("div", undefined, "guideLocations");
    if (task.round !== rounds) return row;
    for (const {h, name, exact} of targets(task)) {
      const note = node("small");
      note.setAttribute("role","status");
      const link = button((exact ? "定位 " : "相关位置 ") + name, () => {
        if (!busy) locateInEda(h, note, link, task.round);
      }, "guideLocate");
      link.prepend(studio.icon("chip"));
      link.title = h.location.label;
      row.append(link, note);
    }
    return row;
  }
  function render() {
    const panel = el("guidePanel"), tasks = guides.get(current);
    panel.replaceChildren();
    if (!tasks?.length) return;
    const task = tasks[index], {check, action, input} = task;
    const top = node("div", undefined, "row guideTop");
    const done = tasks.filter(t => t.input.checked).length;
    top.append(node("strong", "第 " + current + " 轮排查"), node("small", "已完成 " + done + " / " + tasks.length));
    const steps = node("div", undefined, "guideSteps");
    for (const [i, item] of tasks.entries()) {
      const b = button((item.input.checked ? "✓ " : "") + (i+1), () => open(current, i));
      b.title = item.check.instruction;
      b.setAttribute("aria-label", "第 " + (i+1) + " 项 " + item.check.instruction);
      if (index === i) b.setAttribute("aria-current", "step");
      steps.append(b);
    }
    const body = node("article", undefined, "guideInstruction");
    body.append(node("small", label(action)), node("h3", check.instruction), locationRow(task));
    const main = button(label(action), () => {
      if (!busy) fillCheck(check, current, input, task.evidence, action, true);
    }, "primary guidedAction");
    const manual = button(input.checked ? "撤销标记" : "手动标记", () => input.click(), "quiet manualStep");
    manual.disabled = input.disabled;
    const actions = node("div", undefined, "actions");
    actions.append(main);
    if (/波形|重抓|采集|日志|上升时间|串口启动/.test(check.instruction) && action.kind !== "setup")
      actions.append(button("补充附件", () => { if (!busy) el("files").click(); }, "quiet"));
    if (!reading(task)) actions.append(manual);
    if (["voltage","current","resistance","continuity"].includes(action.metric)) {
      const tip = ["resistance","continuity"].includes(action.metric)
        ? "先确认已断电和放电，再测阻值或通断。"
        : "核对测点、参考地、量程和当前工况。可按手册填写参考范围。";
      body.append(node("small", tip, "measureHint"));
    }
    body.append(actions);
    panel.append(top, steps, body);
    const m = reading(task);
    const decision = interpret(task, m);
    if (m) {
      const info = node("small", (m.id || "待提交") + " · " + m.point + " · " +
        (m.rx_hex || m.receiver_baud && m.receiver_baud + (m.unit ? "" : " baud") || m.value || m.change_summary || (m.value === 0 ? "0" : "")) + " " + (m.unit || ""));
      panel.append(info);
    }
    if (decision) panel.append(resultBox(decision));
    const branches = branchCards(check.expected_if_true, check.expected_if_false);
    if (decision?.branch) branches.querySelector("." + decision.branch)?.classList.add("suggested");
    panel.append(branches);
    const nav = node("div", undefined, "row guideNext");
    const prev = button("上一项", () => open(current, index-1), "quiet");
    prev.disabled = index === 0;
    const next = tasks.findIndex((s,i) => i > index && !s.input.checked);
    const other = next >= 0 ? next : tasks.findIndex((s,i) => i !== index && !s.input.checked);
    if (other >= 0) nav.append(prev,button("继续第 " + (other+1) + " 项 →", () => open(current, other)));
    else nav.append(prev,button("回到对话", () => { studio.panel(false); description.focus(); }));
    panel.append(nav, node("small", "手动标记只保存进度。补充的读数将在发送后参与分析。", "guideFoot"));
  }
  function link(check, round, fromGuide) {
    const task = guides.get(round)?.find(t => t.check === check);
    linkedCheck = {id:check.id, round, task, fromGuide};
    if (task) {
      current = round;
      index = guides.get(round).indexOf(task);
    }
    el("checkOrigin").textContent = "第 " + round + " 轮 · " + check.instruction;
    el("checkDecision").hidden = !task || task.action.rule === "twoPads" || ["sw_retest","uart_rx","uart_config"].includes(task.action.metric);
    el("checkAnswer").replaceChildren(new Option("待判断",""),
      new Option("符合 · " + check.expected_if_true,"yes"), new Option("符合 · " + check.expected_if_false,"no"));
  }
  function readLimits() {
    if (!units[metric.value]) return null;
    const a = el("refLow"), b = el("refHigh");
    if (!a.value && !b.value && !a.validity.badInput && !b.validity.badInput) return null;
    const low = a.valueAsNumber, high = b.valueAsNumber;
    if (![low, high].every(Number.isFinite) || low > high || (metric.value !== "voltage" && low < 0))
      throw Error("请核对上下限，或将两个参考值都留空。");
    return {low, high, unit:el("measurementUnit").value};
  }
  function live() {
    const box = el("liveReading"), input = readingInput();
    box.hidden = true;
    el("referenceRange").hidden = !units[metric.value];
    el("refUnit").textContent = "单位同读数 " + el("measurementUnit").value + "。请按器件手册和当前工况填写。";
    if (!input.value.trim()) return;
    const data = {metric:metric.value, point:el("measurementPoint").value.trim(), unit:el("measurementUnit").value, kind:readingKind.value,
      receiver_baud:el("receiverBaud").valueAsNumber, value:units[metric.value] ? input.valueAsNumber : input.value,
      check_answer:linkedCheck && el("checkAnswer").value, passed:el("swRetestPassed").checked,
      only_target_changed:el("swOnlyTargetChanged").checked, only_receiver_changed:el("onlyReceiverChanged").checked,
      capture_sha256:el(metric.value === "uart_rx" ? "txCapture" : "swRetestCapture").value};
    try { data.reference = readLimits(); } catch { return; }
    const decision = interpret(linkedCheck?.task, data);
    if (!decision || decision.heading === "已记录观察") return;
    box.replaceChildren(resultBox(decision));
    box.hidden = false;
  }
  function clearLimits() {
    el("refLow").value = el("refHigh").value = "";
    live();
  }
  function start() {
    for (const id of ["measurementUnit", "measurementMetric"]) el(id).addEventListener("change", clearLimits);
    el("measurementEditor").addEventListener("input", live);
    el("measurementEditor").addEventListener("change", live);
    el("measurementPoint").addEventListener("input", clearLimits);
    live();
  }
  function afterAdd(previous) {
    if (!previous?.fromGuide) return false;
    open(previous.round);
    return true;
  }
  return {reset, register, open, render, link, readLimits, live, start, afterAdd, interpret, resultBox};
})();
