"use strict";

const el = id => document.getElementById(id);
const files = new Map();       // Display name -> local file or restored metadata
const sent = new Map();        // SHA-256 -> original server name and archive members
const excluded = new Set();
const edaMeta = new Map();
const excludedMeasurementIds = new Set();
let measurements = [], linkedCheck = null, csvSpecs = Object.create(null);
let sessionSource = "measured", activeReview = null, onlineAvailable = null;
let verifiedCliModel = "";
let demo = null;
const restored = new Set();
const design = /\.(esch2|epcb2|eprj3|epro2?|esym|efoo)$/i;
const description = el("description");
const originalPlaceholder = description.placeholder;
let sessionId = "", rounds = 0, pairVersion = 0, pairCode = "";
let receiving = false;
let lastMarkdown = "", lastJson = "", busy = false;

function node(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}

function button(text, action, cls) {
  const b = node("button", text, cls);
  b.type = "button";
  b.onclick = action;
  return b;
}

function status(message, bad = false) {
  el("status").textContent = message;
  el("status").classList.toggle("error", bad);
}

async function post(path, data, signal) {
  const res = await fetch(path, {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data), signal
  });
  const body = await res.json();
  if (!res.ok) throw Error(body.error || "请求失败");
  return body;
}

const templates = {
  damage: "【短路或发热】\n板号与故障经过：\n异常位置或发热器件：\n断电后电源轨对地阻值：\n已有电压、电流记录：",
  silent: "【上电无响应】\n板号与预期功能：\n上电现象：\n电源、复位与时钟读数：\n固件版本与接口配置：",
  design: "【输出纹波异常】\n板号与输入、负载条件：\n异常频率与触发条件：\n测点、探头接法与带宽：\n预期与实测峰峰值："
};
function countCharacters() {
  studio.resize();
  el("charCount").textContent = description.value.length + " / " + description.maxLength;
}
description.oninput = countCharacters;
for (const trigger of document.querySelectorAll("[data-template]")) {
  trigger.onclick = () => {
    const text = (description.value ? "\n\n" : "") + templates[trigger.dataset.template];
    if (description.value.length + text.length > description.maxLength) {
      status("加入模板会超过字数上限，已保留原文。", true);
      return;
    }
    description.value += text;
    countCharacters();
    if (el("quickMenu")) el("quickMenu").open = false;
    description.focus();
    description.scrollTop = description.scrollHeight;
  };
}
/* A check belongs to its original round, even after a newer report arrives. */
const units = {voltage: ["V", "mV"], resistance: ["Ω", "kΩ", "MΩ"], current: ["mA", "A"]};
const metric = el("measurementMetric"), readingKind = el("measurementKind");
function syncSwRetestCaptures() {
  updateBindings(el("swRetestCapture"));
  updateBindings(el("txCapture"));
}
function updateBindings(sel) {
  const prev = sel.value;
  const opts = [node("option", "不绑定（仅作待验证记录）")];
  opts[0].value = "";
  for (const [name, entry] of files) {
    if (!/\.csv$/i.test(name) || !entry.sha) continue;
    const o = node("option", name + " (" + entry.sha.slice(0, 8) + ")");
    o.value = entry.sha;
    opts.push(o);
  }
  sel.replaceChildren(...opts);
  if ([...sel.options].some(o => o.value === prev)) sel.value = prev;
}
function syncReadingFields() {
  const choices = units[metric.value] || [];
  el("valueField").hidden = el("unitField").hidden = !choices.length;
  el("measurementUnit").replaceChildren(...choices.map(u => node("option", u)));
  el("continuityField").hidden = metric.value !== "continuity";
  el("uartFields").hidden = !["uart_rx", "uart_config"].includes(metric.value);
  el("rxField").hidden = metric.value !== "uart_rx";
  el("swRetestFields").hidden = metric.value !== "sw_retest";
  el("noteField").hidden = metric.value !== "other";
  if (metric.value === "sw_retest") {
    readingKind.value = "retest";
    syncSwRetestCaptures();
  }
  if (metric.value === "uart_config") readingKind.value = "measured";
  syncReadingKind();
  guidance.live();
  el("measurementError").textContent = "";
}
function syncReadingKind() {
  el("receiverField").hidden = el("txBinding").hidden = readingKind.value !== "retest" || metric.value !== "uart_rx";
  if (el("receiverField").hidden) el("onlyReceiverChanged").checked = false;
}
metric.onchange = syncReadingFields;
readingKind.onchange = syncReadingKind;
function unlinkCheck() {
  linkedCheck = null;
  el("checkDecision").hidden = true;
  el("checkAnswer").value = "";
  el("liveReading").hidden = true;
  el("checkOrigin").textContent = "";
  el("checkLink").hidden = true;
}
el("unlinkCheck").onclick = unlinkCheck;
function resetReading() {
  unlinkCheck();
  el("referenceRange").open = false;
  for (const input of el("measurementEditor").querySelectorAll("input")) {
    if (input.type === "checkbox") input.checked = false;
    else input.value = "";
  }
  el("continuityValue").value = "";
  el("txCapture").value = el("swRetestCapture").value = "";
  readingKind.value = "measured";
  metric.value = "voltage";
  syncReadingFields();
  syncReadingKind();
}
function readingInput() {
  return el(({
    continuity: "continuityValue",
    uart_config: "receiverBaud",
    uart_rx: "rxHex",
    sw_retest: "swChangeSummary",
    other: "measurementNote"
  })[metric.value] || "measurementValue");
}
function checkPoint(check) {
  if (check.point) return check.point;
  const text = check.instruction;
  const points = text.match(/\b(?:[A-Z]{1,4}\d+(?:[-.]\d+)?(?:\s*\/\s*[A-Z][A-Z0-9_]*\b(?![-.]\d))?|VIN|VOUT|VCC|VDD|EN|NRST|TX|RX|3V3|5V)\b/g) || [];
  return points.length === 1 && !/分别|各路|两端|多个|依次|→|\/[^/]+\/|与.*之间/.test(text) ? points[0] : "";
}
function fillCheck(check, round, input, evidence, action, fromGuide = false) {
  if (busy) return;
  if (action.kind === "setup") return fieldDesk.setup(check, evidence);
  if (el("measurementEditor").open && (readingInput().value.trim() || el("measurementCondition").value.trim())
    && !confirm("还有未添加的读数。要放弃这条草稿，切换检查项吗？")) return;
  resetReading();
  guidance.link(check, round, fromGuide);
  el("checkLink").hidden = false;
  el("measurementPoint").value = action.point || "";
  metric.value = action.metric;
  if (action.retest) readingKind.value = "retest";
  syncReadingFields();
  studio.readings(true);
  readingInput().focus();
}
function renderMeasurements() {
  fieldDesk.refresh();
  const list = el("measurementList");
  list.replaceChildren();
  el("measurementCount").textContent = measurements.length;
  studio.chips();
  for (const [index, m] of measurements.entries()) {
    const item = node("li", undefined, "row");
    const value = m.metric === "other" ? m.value || m.note
      : m.metric === "uart_config" ? m.receiver_baud + " baud"
      : m.metric === "uart_rx"
        ? [m.rx_hex, m.receiver_baud && m.receiver_baud + " baud", m.only_receiver_changed && "仅改接收端"].filter(Boolean).join(" · ")
        : m.metric === "sw_retest"
          ? [m.change_summary || m.value, m.passed ? "记录为已恢复" : "未确认恢复", m.only_target_changed && "单变量"].filter(Boolean).join(" · ")
          : [m.value, m.unit].join(" ").trim();
    const label = node("div");
    label.append(node("strong", [m.point, value].filter(Boolean).join(" · ")),
      node("small", [m.id, m.kind === "retest" ? "返修后复测" : "实测读数", m.condition,
        m.check_id && "第 " + m.check_round + " 轮 " + m.check_id].filter(Boolean).join(" · ")));
    if (m.stale_reason) label.append(node("small", "已失效 · " + m.stale_reason, "warning"));
    if (m.reference && !m.stale_reason) label.append(guidance.resultBox(guidance.interpret(null, m)));
    const remove = button("移除", () => {
      if (m.id) excludedMeasurementIds.add(m.id);
      measurements.splice(index, 1);
      renderMeasurements();
    }, "quiet");
    remove.id = "removeMeasurement-" + (m.id || "new-" + index);
    remove.setAttribute("aria-label", "移除 " + m.point + " " + value);
    item.append(label, remove);
    list.append(item);
  }
}
el("addMeasurement").onclick = () => {
  const m = {kind: readingKind.value, metric: metric.value, point: el("measurementPoint").value.trim(),
    condition: el("measurementCondition").value.trim()};
  const input = readingInput(), value = input.value.trim();
  function invalid(target, message) {
    el("measurementError").textContent = message;
    target.focus();
  }
  if (!m.point) return invalid(el("measurementPoint"), "请填写测点或网络名。");
  if (!value) return invalid(input, "请填写读数、通断结果或备注。");
  if (units[m.metric]) {
    if (!Number.isFinite(input.valueAsNumber)) return invalid(input, "请填写有效数值。");
    m.value = input.valueAsNumber;
    if (m.metric !== "voltage" && m.value < 0) return invalid(input, "阻值和电流不能为负。");
    m.unit = el("measurementUnit").value;
    try {
      const limits = guidance.readLimits();
      if (limits) m.reference = limits;
    } catch (error) {
      el("referenceRange").open = true;
      return invalid(el("refLow"), error.message);
    }
  } else if (m.metric === "continuity") {
    m.value = value;
    m.unit = "";
  } else if (m.metric === "uart_config") {
    if (!input.validity.valid || !Number.isSafeInteger(input.valueAsNumber))
      return invalid(input, "接收波特率应为 1 至 4000000 的整数。");
    m.kind = "measured";
    m.receiver_baud = input.valueAsNumber;
  } else if (m.metric === "uart_rx") {
    if (!/^(?:[0-9a-f]{2}\s*){1,32}$/i.test(value)) return invalid(input, "填写 1 至 32 个十六进制字节，例如 55 55 55 55。");
    m.rx_hex = value.match(/[0-9a-f]{2}/gi).join(" ").toUpperCase();
    const baud = el("receiverBaud");
    if (!baud.validity.valid || (baud.value && !Number.isSafeInteger(baud.valueAsNumber))) {
      return invalid(baud, "接收波特率应为 1 至 4000000 的整数。");
    }
    if (baud.value) m.receiver_baud = baud.valueAsNumber;
    m.only_receiver_changed = m.kind === "retest" && el("onlyReceiverChanged").checked;
    if (m.kind === "retest" && el("txCapture").value) m.capture_sha256 = el("txCapture").value;
  } else if (m.metric === "sw_retest") {
    m.kind = "retest";
    m.change_summary = value;
    m.observed_result = el("swObservedResult").value.trim();
    m.only_target_changed = el("swOnlyTargetChanged").checked;
    m.passed = el("swRetestPassed").checked;
    const capSha = el("swRetestCapture")?.value || "";
    if (capSha) m.capture_sha256 = capSha;
  } else {
    m.value = m.note = value;
    m.unit = "";
  }
  if (linkedCheck) {
    m.check_id = linkedCheck.id;
    m.check_round = linkedCheck.round;
    if (el("checkAnswer").value) m.check_answer = el("checkAnswer").value;
  }
  const previousLink = linkedCheck;
  measurements.push(m);
  renderMeasurements();
  resetReading();
  el("measurementEditor").open = false;
  status("读数已添加，将在本轮分析时使用。");
  if (!guidance.afterAdd(previousLink) && studio.inOverlay()) studio.panel(false);
};
el("measurementEditor").onkeydown = e => {
  if (e.key === "Enter" && !e.isComposing && e.target.tagName === "INPUT") {
    e.preventDefault();
    el("addMeasurement").click();
  }
};

function csvUnit(label, time, standalone = false) {
  const token = (label || "").trim().toLowerCase().replace(/[μµ]/g, "u")
    .replace(/^[([]|[\])]$/g, "").trim();
  const key = standalone ? token : token.split(/[_\s[(]+/).at(-1);
  if (time) return /^(sec|seconds?)$/.test(key) ? "s" : /^(msec|milliseconds?)$/.test(key) ? "ms"
    : /^(usec|microseconds?)$/.test(key) ? "us" : /^(nsec|nanoseconds?)$/.test(key) ? "ns"
    : /^[mun]?s$/.test(key) ? key : "";
  if (/^(v|volts?)$/.test(key)) return "V";
  if (/^(mv|millivolts?)$/.test(key)) return "mV";
  if (/^(uv|microvolts?)$/.test(key)) return "uV";
  return key === "logic" || (!standalone && /^(tx|rx|d[0-7])$/.test(token)) ? "logic" : "";
}

const PREAMBLE_KEYS = new Set([
  "record length", "sample interval", "source", "model", "firmware version",
  "memory length", "trigger point", "horizontal units", "vertical units",
  "x units", "y units", "time units", "waveform type", "channel",
  "vertical scale", "vertical offset", "horizontal scale", "increment", "start",
]);

/* Keep only the selected channel in compact chunks. Bound canvas work by width. */
async function drawWave(canvas, file, hint, spec) {
  const text = await file.text();
  if (!canvas.isConnected) return;
  const rawLines = text.split(/\r?\n/);
  const numeric = s => !!s && Number.isFinite(Number(s));
  // Detect delimiter from lower data-bearing lines; only skip leading "; " comments when not semicolon-delimited.
  const probeLines = rawLines.filter(l => l.trim() && !/^\s*(?:#|;\s)/.test(l));
  const probeSample = (probeLines.length > 6 ? probeLines.slice(-16) : probeLines).join("\n");
  const delim = [",", ";", "\t"].map(d => [d, (probeSample.split(d).length - 1)]).sort((a, b) => b[1] - a[1])[0][0];
  const allowSemiComment = delim !== ";";
  const splitRow = line => line.split(delim).map(s => s.trim().replace(/^"|"$/g, "").trim());

  // Pre-scan first ~40 non-empty rows for Tektronix side-by-side metadata (so Source/Units are known before channel selection).
  let headers = [], unitRow = [], channels = [], channelIndex = -1;
  let rigolStart = null, rigolInc = null, tekSideOffset = 0;
  const preambleMeta = {};
  const nonEmptyHead = [];
  for (let i = 0, seen = 0; i < rawLines.length && seen < 40; i++) {
    const ln = rawLines[i];
    if (!ln.trim() || ln.trim().startsWith("#")) continue;
    if (allowSemiComment && seen === 0 && ln.trimStart().startsWith("; ")) continue;
    nonEmptyHead.push(splitRow(ln));
    seen++;
  }
  if (nonEmptyHead.length >= 2 && nonEmptyHead[0].length >= 5
      && nonEmptyHead.slice(0, Math.min(6, nonEmptyHead.length)).every(
        r => r.length === nonEmptyHead[0].length && r[2] === "" && numeric(r[3]) && numeric(r[4]))) {
    tekSideOffset = 3;
    for (const r of nonEmptyHead) {
      if (r[0] && r[1]) preambleMeta[r[0].toLowerCase()] = r[1];
    }
    const chCount = nonEmptyHead[0].length - 4;
    const src = preambleMeta.source || preambleMeta.channel;
    headers = ["TIME", ...Array.from({length: chCount}, (_, i) => (chCount === 1 && src ? src : "CH" + (i + 1)))];
    const pt = csvUnit(preambleMeta["horizontal units"] || preambleMeta["x units"] || preambleMeta["time units"] || "", true, true);
    const pv = csvUnit(preambleMeta["vertical units"] || preambleMeta["y units"] || "", false, true);
    if (pt || pv) unitRow = [pt, ...Array(chCount).fill(pv)];
    channels = headers.slice(1);
    channelIndex = headers.indexOf(spec.channel || channels[0], 1);
  }

  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
  const chunks = [];
  const block = 16384;
  let n = 0, invalid = false, leadingComment = true;
  for (const line of rawLines) {
    if (!line.trim() || line.trim().startsWith("#")) continue;
    if (allowSemiComment && leadingComment && line.trimStart().startsWith("; ")) continue;
    leadingComment = false;
    const rawCells = splitRow(line);
    let cells = rawCells;
    if (tekSideOffset) {
      if (rawCells.length < 5 || rawCells[2] !== "") { invalid = true; continue; }
      cells = rawCells.slice(tekSideOffset);
    } else if (channelIndex < 0) {
      while (cells.length > 2 && !cells.at(-1)) cells.pop();
      if (cells.length < 2) continue;
      // Rigol Sequence + Start/Increment header & meta row (validate every channel unit)
      if (headers.length >= 4 && headers.at(-2)?.toLowerCase() === "start"
          && headers.at(-1)?.toLowerCase() === "increment"
          && cells.length === headers.length
          && /^(sequence|seq|index|point)$/i.test(cells[0])
          && numeric(cells.at(-2)) && numeric(cells.at(-1)) && Number(cells.at(-1)) > 0
          && cells.slice(1, -2).every(u => !!csvUnit(u, false, true))) {
        rigolStart = Number(cells.at(-2));
        rigolInc = Number(cells.at(-1));
        headers = headers.slice(0, -2);
        unitRow = ["s", ...cells.slice(1, -2)];
        continue;
      }
      if (!numeric(cells[0])) {
        if (cells.length === 2 && PREAMBLE_KEYS.has(cells[0].toLowerCase())) {
          preambleMeta[cells[0].toLowerCase()] = cells[1];
          continue;
        }
        if (headers.length === cells.length && cells.filter(Boolean).length >= 2
            && cells.every((s, i) => !s || csvUnit(s, i === 0, true))) {
          unitRow = cells;
        } else if (Object.keys(preambleMeta).length && cells.length >= 2
            && cells.every((s, i) => !s || csvUnit(s, i === 0, true))
            && cells.filter(Boolean).length >= 2) {
          // Siglent headerless unit row after preamble metadata (e.g. "Second,Volt")
          unitRow = cells;
          const src = preambleMeta.source || preambleMeta.channel;
          headers = ["Time", ...(cells.length === 2 && src ? [src]
            : Array.from({length: cells.length - 1}, (_, i) => "CH" + (i + 1)))];
        } else {
          if (cells[0] && cells[1]) preambleMeta[cells[0].toLowerCase()] = cells[1];
          headers = cells;
          unitRow = [];
        }
        continue;
      }
      if (!unitRow.length && Object.keys(preambleMeta).length) {
        const pt = csvUnit(preambleMeta["horizontal units"] || preambleMeta["x units"] || preambleMeta["time units"] || "", true, true);
        const pv = csvUnit(preambleMeta["vertical units"] || preambleMeta["y units"] || "", false, true);
        if (pt || pv) unitRow = [pt, ...Array(headers.length - 1).fill(pv)];
      }
      channels = headers.slice(1).filter((name, i) => name && numeric(cells[i + 1]));
      channelIndex = headers.indexOf(spec.channel || channels[0], 1);
      if (channelIndex < 1) break;
    }
    const rawT = Number(cells[0]);
    const t = rigolInc !== null ? rigolStart + rawT * rigolInc : rawT;
    const v = Number(cells[channelIndex]);
    if (!numeric(cells[0]) || !numeric(cells[channelIndex]) || t <= maxX) {
      invalid = true;
      continue;
    }
    minX = Math.min(minX, t);
    maxX = Math.max(maxX, t);
    minY = Math.min(minY, v);
    maxY = Math.max(maxY, v);
    const offset = (n % block) * 2;
    if (!offset) chunks.push(new Float64Array(block * 2));
    const data = chunks[chunks.length - 1];
    data[offset] = t;
    data[offset + 1] = v;
    n++;
  }
  const channel = headers[channelIndex];
  const time = spec.time_unit || csvUnit(headers[0], true) || csvUnit(unitRow[0], true);
  const unit = spec.unit || csvUnit(unitRow[channelIndex], false) || csvUnit(channel, false);
  const secIdx = spec.secondary_channel ? headers.indexOf(spec.secondary_channel, 1) : -1;
  const secUnit = secIdx > 0 ? (spec.secondary_unit || csvUnit(unitRow[secIdx], false) || csvUnit(headers[secIdx], false)) : "ok";
  const info = {channels, missing: !time || !unit || !secUnit, time, minX, maxX};
  if (invalid || n < 2 || info.missing) {
    hint.className = "warning";
    hint.textContent = invalid || n < 2 ? "请检查数值与时间顺序，至少需要两个递增样本。"
      : "请补选" + [!time && "时间单位", !unit && "数值单位", !secUnit && "第二通道单位"].filter(Boolean).join("和") + "。";
  } else {
    hint.className = "";
    hint.textContent = time + " → " + channel + " (" + unit + ") · " + n.toLocaleString() + " 点";
  }
  if (n < 2) { canvas.hidden = true; return info; }
  canvas.setAttribute("aria-label", file.name + " · " + channel + " 波形");
  const w = canvas.clientWidth || 320, h = 106, dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(w * dpr);
  canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  const y = v => maxY === minY ? h / 2 : h - 10 - (v - minY) / (maxY - minY) * (h - 20);
  ctx.save();
  ctx.strokeStyle = "rgba(92, 134, 168, 0.28)";
  ctx.lineWidth = 1;
  ctx.setLineDash([3, 5]);
  ctx.beginPath();
  ctx.moveTo(0, Math.round(h / 2) + 0.5);
  ctx.lineTo(w, Math.round(h / 2) + 0.5);
  ctx.stroke();
  ctx.restore();
  ctx.strokeStyle = "#54e5c3";
  ctx.lineWidth = 1.6;
  ctx.shadowColor = "rgba(84, 229, 195, 0.45)";
  ctx.shadowBlur = 4;
  ctx.beginPath();
  let column = -1, low, high, last;
  // Keep just the sample times at each pixel boundary, regardless of the CSV size.
  const ticks = [];
  if (!invalid && time) info.axis = {ticks, width: w, minX, maxX, time};
  function finishColumn() {
    if (column < 0) return;
    if (low !== high) {
      ctx.lineTo(column, y(low));
      ctx.lineTo(column, y(high));
      ctx.lineTo(column, y(last));
    }
  }
  for (let i = 0; i < n; i++) {
    const data = chunks[Math.floor(i / block)], offset = (i % block) * 2;
    const x = 6 + Math.floor((data[offset] - minX) / (maxX - minX) * (w - 12));
    const v = data[offset + 1];
    if (column !== x) {
      ticks.push({x, first: data[offset], last: data[offset]});
      finishColumn();
      if (column < 0) ctx.moveTo(x, y(v));
      else if (unit === "logic") ctx.lineTo(x, y(last));
      ctx.lineTo(x, y(v));
      column = x;
      low = high = v;
    }
    ticks[ticks.length - 1].last = data[offset];
    low = Math.min(low, v);
    high = Math.max(high, v);
    last = v;
  }
  finishColumn();
  ctx.stroke();
  return info;
}

function windowEditor(grid, spec, save) {
  const fields = ["分析起点", "分析终点"].map((label, i) => {
    const input = node("input");
    input.type = "number";
    input.step = "any";
    input.dataset.window = i ? "end" : "start";
    input.value = spec.window?.[i] ?? "";
    input.placeholder = "留空使用全段";
    input.oninput = commit;
    const group = node("label", label);
    group.append(input);
    grid.append(group);
    return input;
  });
  const message = node("small");
  const reset = button("恢复全段", () => {
    for (const field of fields) field.value = "";
    commit();
  });
  const row = node("div", undefined, "wide windowLine");
  row.append(message, reset);
  grid.append(row);
  let preview, axis, overlay, caption;
  function paint(range) {
    reset.hidden = !range && !fields.some(f => f.value);
    const unit = spec.time_unit || axis?.time || "";
    message.textContent = unit ? "时间单位 " + unit + " · 含起止样本" : "采用 CSV 时间列单位";
    if (!overlay || !axis) return;
    const {minX, maxX, width} = axis;
    const ctx = overlay.getContext("2d");
    ctx.clearRect(0, 0, width, 106);
    caption.textContent = range ? "选区 " + range.join(" ～ ") + " " + unit
      : minX + " ～ " + maxX + " " + unit + " · 拖选分析区间";
    if (!range) return;
    const px = t => Math.max(0, Math.min(width, 6 + (t - minX) * (width - 12) / (maxX - minX)));
    const a = px(range[0]), b = px(range[1]);
    ctx.fillStyle = "rgba(2,8,14,.72)";
    ctx.fillRect(0, 0, a, 106);
    ctx.fillRect(b, 0, width - b, 106);
    ctx.fillStyle = "#ffd178";
    ctx.fillRect(a, 0, 1.5, 106);
    ctx.fillRect(b, 0, 1.5, 106);
  }
  function commit() {
    const [left, right] = fields;
    const range = fields.map(f => f.valueAsNumber);
    const empty = fields.every(f => f.value === "");
    let error = "";
    if (!empty && (!range.every(Number.isFinite) || range[0] >= range[1])) {
      error = "请填写两个时间值，起点须小于终点。";
    } else if (!empty && axis && (range[1] < axis.minX || range[0] > axis.maxX)) {
      error = "所选区间没有覆盖当前波形。";
    }
    left.setCustomValidity(error);
    right.setCustomValidity(error);
    if (!error) {
      if (empty) delete spec.window;
      else spec.window = range;
      save();
    }
    paint(spec.window);
    if (error) message.textContent = error;
    message.className = error ? "warning" : "";
  }
  paint(spec.window);
  return (wrap, info) => {
    preview = wrap;
    axis = info?.axis;
    overlay = preview.querySelector(".windowOverlay");
    caption = preview.querySelector(".windowCaption");
    caption.hidden = overlay.hidden = !axis;
    if (!axis) return;
    overlay.width = axis.width;
    overlay.height = 106;
    let anchor = null;
    function pick(event) {
      const rect = overlay.getBoundingClientRect();
      const x = (event.clientX - rect.left) / rect.width * axis.width;
      return axis.ticks.reduce((a, b) => Math.abs(x - a.x) <= Math.abs(x - b.x) ? a : b);
    }
    function rangeTo(event) {
      const to = pick(event);
      return [Math.min(anchor.first, to.first), Math.max(anchor.last, to.last)];
    }
    overlay.onpointerdown = event => {
      if (busy || event.button !== 0 || !event.isPrimary) return;
      anchor = pick(event);
      overlay.setPointerCapture(event.pointerId);
    };
    overlay.onpointermove = event => { if (anchor && event.isPrimary) paint(rangeTo(event)); };
    overlay.onpointerup = event => {
      if (!anchor || !event.isPrimary) return;
      const range = rangeTo(event);
      anchor = null;
      if (!busy && range[0] < range[1]) {
        fields.forEach((field, i) => { field.value = range[i]; });
        grid.closest("details").open = true;
        commit();
      } else paint(spec.window);
    };
    overlay.onpointercancel = () => { anchor = null; paint(spec.window); };
    paint(spec.window);
  };
}

function syncEditor(grid, spec, save, mode) {
  const sync = node("details", undefined, "wide syncSetup");
  const fields = node("div", undefined, "compactGrid");
  sync.append(node("summary", "对齐启动日志与复位波形"),
    node("small", "使用两份采集中都能辨认的同一事件。两处时刻统一填毫秒，软件仅平移时间轴。"),
    fields);
  grid.append(sync);
  const log = node("select");
  log.dataset.sync = "log_sha256";
  log.append(new Option("不对齐，仅看波形", ""));
  for (const [file, entry] of files) {
    if (entry.sha && /\.(log|jsonl|txt|dump|crash)$/i.test(file)) log.append(new Option(file, entry.sha));
  }
  const hash = spec.sync?.log_sha256;
  if (hash && ![...log.options].some(o => o.value === hash)) log.append(new Option("原日志已移除，请重新选择", hash));
  log.value = hash || "";
  const pick = node("label", "对应启动日志", "wide");
  pick.append(log);
  fields.append(pick);
  const controls = {};
  const hint = node("small", "", "wide");
  function update() {
    const active = Boolean(log.value);
    for (const input of Object.values(controls)) {
      input.disabled = !active;
      input.required = active;
    }
    if (active) {
      spec.sync = {log_sha256: log.value};
      for (const [key, input] of Object.entries(controls)) {
        spec.sync[key] = input.value === "" ? null : input.valueAsNumber;
      }
      const {wave_ms, log_ms} = spec.sync;
      hint.textContent = wave_ms == null || log_ms == null ? "请填写共同事件在两边的时刻。"
        : "对齐时刻 = 日志时刻 " + (wave_ms < log_ms ? "− " : "+ ") + Number(Math.abs(wave_ms - log_ms).toFixed(6)) + " ms";
    } else {
      delete spec.sync;
      hint.textContent = log.options.length > 1 ? "没有可靠共同标记时，请保留不对齐。" : "先上传带时间戳的 .log 或 .jsonl 日志。";
    }
    save();
  }
  for (const [key, caption] of [["log_ms", "日志标记 (ms)"], ["wave_ms", "波形标记 (ms)"],
                                 ["max_delay_ms", "复位释放至启动的最大延迟 (ms)"]]) {
    const label = node("label", caption, key === "max_delay_ms" ? "wide" : "");
    const input = node("input");
    input.dataset.sync = key;
    input.type = "number";
    input.step = "any";
    if (key === "max_delay_ms") { input.min = "0.000001"; input.max = "60000"; }
    input.value = spec.sync?.[key] ?? (key === "max_delay_ms" ? "100" : "");
    input.oninput = update;
    controls[key] = input;
    label.append(input);
    fields.append(label);
  }
  fields.append(hint);
  log.onchange = update;
  const toggle = () => {
    sync.hidden = Boolean(mode.value && mode.value !== "reset");
    if (sync.hidden && log.value) { log.value = ""; update(); }
  };
  mode.addEventListener("change", toggle);
  toggle();
  for (const input of Object.values(controls)) input.disabled = !hash;
  if (hash) {
    sync.open = true;
    update();
  } else {
    hint.textContent = log.options.length > 1 ? "没有可靠共同标记时，请保留不对齐。" : "先上传带时间戳的 .log 或 .jsonl 日志。";
  }
}

function csvSettings(li, name, entry) {
  const key = entry.sha || name;
  const spec = {...(csvSpecs[key] || csvSpecs[name])};
  if (key !== name && csvSpecs[name]) {
    csvSpecs[key] = spec;
    delete csvSpecs[name];
  }
  const details = node("details", undefined, "csvSettings");
  details.id = "csv-" + key;
  const grid = node("div", undefined, "compactGrid");
  details.append(node("summary", "单位与通道设置"), grid);
  details.open = !!entry.settingsOpen;
  details.ontoggle = () => { entry.settingsOpen = details.open; };
  li.append(details);
  function field(title, prop, choices) {
    const label = node("label", title);
    const input = node(choices ? "select" : "input");
    input.id = "csv-" + key + "-" + prop;
    input.dataset.spec = prop;
    if (choices) {
      const labels = prop === "task" ? {dc: "直流", ripple: "纹波", uart: "UART", i2c: "I²C", spi: "SPI", pwm: "PWM", reset: "复位/电源", can: "CAN", rs485: "RS485", usb: "USB"}
        : (prop === "unit" || prop === "secondary_unit") ? {logic: "逻辑 0-1"} : {};
      for (const value of ["", ...choices]) {
        const option = node("option", Object.hasOwn(labels, value) ? labels[value] : value || "自动");
        option.value = value;
        input.append(option);
      }
    } else {
      input.maxLength = 120;
      input.placeholder = prop === "channel" || prop === "secondary_channel" ? "自动，或填写列名" : "可选";
    }
    input.value = prop === "task" && spec.task === "auto" ? "" : spec[prop] || "";
    input[choices ? "onchange" : "oninput"] = () => {
      const value = input.value.trim();
      if (value) spec[prop] = value;
      else delete spec[prop];
      if (prop === "channel" && spec.secondary_channel && spec.secondary_channel === value) {
        delete spec.secondary_channel;
        const secEl = grid.querySelector('[data-spec="secondary_channel"]');
        if (secEl) secEl.value = "";
      }
      csvSpecs[key] = spec;
      if (entry.file && ["time_unit", "unit", "channel", "secondary_channel", "secondary_unit"].includes(prop)) {
        preview();
      }
    };
    label.append(input);
    grid.append(label);
    return input;
  }
  let bindWindow;
  function controls(info) {
    const channels = info?.channels || [];
    if (channels.length > 1 || (channels.length && spec.channel)) {
      field("通道", "channel", channels).parentElement.className = "wide";
    } else if (!channels.length) {
      field("通道", "channel").parentElement.className = "wide";
    }
    if (channels.length > 1) {
      field("第二通道", "secondary_channel", channels).parentElement.className = "wide";
    } else if (!channels.length && spec.secondary_channel) {
      field("第二通道", "secondary_channel").parentElement.className = "wide";
    }
    field("时间单位", "time_unit", ["s", "ms", "us", "ns"]);
    field("数值单位", "unit", ["V", "mV", "uV", "logic"]);
    if (channels.length > 1 || spec.secondary_channel || spec.secondary_unit) {
      field("第二通道单位", "secondary_unit", ["V", "mV", "uV", "logic"]);
    }
    const mode = field("分析模式", "task", ["dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"]);
    field("测点名", "point");
    bindWindow = windowEditor(grid, spec, () => { csvSpecs[key] = spec; });
    const binding = node("label", "对应 PCB 焊盘");
    const pin = node("input");
    pin.placeholder = "位号-引脚，如 H4-15";
    pin.value = spec.probe?.join("-") || "";
    pin.maxLength = 120;
    pin.oninput = () => {
      const match = /^(.+)-([^-]+)$/.exec(pin.value.trim());
      if (match) spec.probe = match.slice(1);
      else delete spec.probe;
      pin.setCustomValidity(pin.value.trim() && !match ? "请输入位号-引脚，如 H4-15" : "");
      csvSpecs[key] = spec;
    };
    binding.append(pin);
    grid.append(binding);
    syncEditor(grid, spec, () => { csvSpecs[key] = spec; }, mode);
    const setup = node("details", undefined, "wide captureSetup");
    const setupFields = node("div", undefined, "compactGrid");
    setup.append(node("summary", "采集条件与探头倍率"), setupFields);
    grid.append(setup);
    for (const [keyName, title, type] of [
      ["load_mA", "负载 (mA)", "number"], ["input_V", "输入 (V)", "number"],
      ["bandwidth_MHz", "带宽 (MHz)", "number"], ["sample_rate_Hz", "采样率 (Hz)", "number"],
      ["probe", "探头与接地", "text"], ["coupling", "耦合方式", "select"],
      ["probe_factor", "实际探头倍率 (×)", "number"], ["channel_factor", "仪器通道倍率 (×)", "number"]
    ]) {
      const label = node("label", title);
      const item = node(type === "select" ? "select" : "input");
      if (type === "select") item.append(new Option("未填", ""), new Option("AC"), new Option("DC"));
      else item.type = type;
      if (type === "number") { item.min = "0"; item.step = "any"; }
      if (keyName.endsWith("_factor")) { item.min = ".01"; item.max = "100000"; item.placeholder = "可选，如 10"; }
      if (type === "text") item.maxLength = 120;
      item.value = spec.setup?.[keyName] ?? "";
      item.dataset.setup = keyName;
      item.oninput = () => {
        spec.setup ||= {};
        if (item.value.trim()) spec.setup[keyName] = item.value.trim();
        else delete spec.setup[keyName];
        csvSpecs[key] = spec;
      };
      label.append(item);
      setupFields.append(label);
    }
    if (entry.settingsOpen === undefined && info?.missing) details.open = true;
  }
  function preview() {
    const selection = JSON.stringify([spec.channel, spec.time_unit, spec.unit, spec.secondary_channel, spec.secondary_unit]);
    if (entry.preview?.selection !== selection) entry.preview = null;
    if (!entry.preview) {
      const canvas = node("canvas", undefined, "wave");
      canvas.setAttribute("role", "img");
      const hint = node("small", "正在读取波形…");
      li.querySelector(".wavePreview")?.remove();
      const wrap = node("div", undefined, "wavePreview");
      const overlay = node("canvas", undefined, "windowOverlay");
      const caption = node("small", "", "windowCaption");
      overlay.setAttribute("aria-hidden", "true");
      overlay.hidden = caption.hidden = true;
      const plot = node("div", undefined, "wavePlot");
      plot.append(canvas, overlay);
      wrap.append(plot, hint, caption);
      details.before(wrap);
      const ready = fieldDesk.previewFile(entry)
        .then(file => drawWave(canvas, file, hint, {...spec}))
        .catch(err => {
          hint.textContent = entry.file ? "无法预览，请检查 CSV 格式。" : err.message;
          canvas.hidden = true;
          return entry.csvInfo;
        });
      entry.preview = {wrap, selection, ready};
    }
    const cached = entry.preview;
    details.before(cached.wrap);
    cached.ready.then(info => {
      if (!details.isConnected || entry.preview !== cached) return;
      if (!grid.childElementCount) controls(info);
      bindWindow(cached.wrap, info);
    });
  }
  if (entry.file || entry.retained) preview();
  else controls(entry.csvInfo);
}

/* Attachment lifecycle */
function kind(name) {
  if (design.test(name)) return "EDA 工程";
  if (/\.zip$/i.test(name)) return "ZIP";
  if (/\.csv$/i.test(name)) return "波形 CSV";
  if (/\.(png|jpe?g|webp)$/i.test(name)) return "板照";
  if (/\.(ioc|c|h|cpp|hpp|ino|ld|dts|dtsi|conf|ini)$|(?:^|\/)sdkconfig$/i.test(name)) return "固件";
  if (/\.(elf|axf)$/i.test(name)) return "调试映像";
  if (/\.(log|jsonl|crash|dump|map)$/i.test(name) || /\.snapshot\.json$/i.test(name)) return "运行态";
  if (/\.pdf$/i.test(name)) return "PDF";
  return "文本";
}

function setIncluded(entry, include) {
  const stored = sent.get(entry.sha) || entry.retainedMembers;
  if (!stored) return;
  for (const sha of stored.hashes) {
    if (include) {
      if (excluded.delete(sha)) restored.add(sha);
    } else { excluded.add(sha); restored.delete(sha); }
  }
}

function removeFile(name) {
  const entry = files.get(name);
  if (entry.url) URL.revokeObjectURL(entry.url);
  setIncluded(entry, false);
  delete csvSpecs[entry.sha];
  delete csvSpecs[name];
  files.delete(name);
  edaMeta.delete(name);
}

function showIdentity(boards = []) {
  const identities = boards.length ? boards : [...edaMeta.values()];
  const names = new Set(identities.map(b =>
    [b.project || b.projectName, b.board || b.boardName].filter(Boolean).join(" / ")).filter(Boolean));
  const fallback = [...files.keys()].find(name => design.test(name));
  const label = [...names].join(" · ") || fallback || "未载入工程";
  el("identity").textContent = label;
  el("identity").title = label;
}

function renderFiles() {
  syncOfflineWarning();
  syncSwRetestCaptures();
  const list = el("filesList");
  list.replaceChildren();
  el("fileCount").textContent = files.size;
  studio.chips();
  for (const [name, entry] of files) {
    const li = node("li", undefined, "attachment");
    const type = kind(name);
    const size = entry.bytes == null ? "" : entry.bytes < 1024 ? entry.bytes + " B"
      : entry.bytes < 1048576 ? (entry.bytes / 1024).toFixed(1) + " KiB"
      : (entry.bytes / 1048576).toFixed(2) + " MiB";
    const head = node("div", undefined, "row");
    const remove = button("移除", () => {
      removeFile(name);
      renderFiles();
      showIdentity();
      status(sent.has(entry.sha) ? "已从后续分析中移除，历史报告仍保留该证据。" : "");
    }, "quiet");
    remove.setAttribute("aria-label", "移除 " + name);
    head.append(node("span", type, "badge"), node("strong", name), remove);
    li.append(head, node("small", [size, entry.file ? (entry.memoryOnly ? "仅内存 · 下一轮重新读取" : sent.has(entry.sha) ? "已上传" : "待上传")
      : "已上传 · 历史附件只读，可移除或重新选择原文件"].filter(Boolean).join(" · ")));
    list.append(li);
    if (type === "波形 CSV") csvSettings(li, name, entry);
    if (!entry.file) continue;
    if (type === "板照") {
      const image = node("img", undefined, "thumb");
      image.alt = name + " 预览";
      entry.url ||= URL.createObjectURL(entry.file);
      image.src = entry.url;
      const row = node("div", undefined, "actions");
      row.append(image, button(entry.box ? "重新框选 ROI" : "框选 ROI", () => openRoi(name, entry)));
      if (entry.box) row.append(node("code", "ROI " + entry.box.map(v => v.toFixed(2)).join(", "), "badge"));
      li.append(row);
    } else if (type === "PDF") {
      const label = node("label", "页码");
      const input = node("input");
      input.placeholder = "默认前 4 页，例如 1,3";
      input.value = entry.pages || "";
      input.oninput = () => { entry.pages = input.value.trim(); };
      label.append(input);
      li.append(label);
    }
  }
}

async function addFile(file, name, identity, version) {
  const hash = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
  const sha = Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, "0")).join("");
  if (version !== pairVersion) return;
  // The server deduplicates by digest and retains the earliest name for ROI and PDF maps.
  const duplicate = [...files].find(([, entry]) => entry.sha === sha);
  const key = sent.get(sha)?.name || duplicate?.[0] || name;
  const old = files.get(key);
  if (old && old.sha !== sha) removeFile(key);
  const entry = old?.sha === sha ? old : {sha, bytes: file.size};
  if (!entry.file) delete entry.preview;
  entry.file ||= file;
  setIncluded(entry, true);
  files.set(key, entry);
  if (identity) edaMeta.set(key, identity);
}

async function addFiles(selected, folder = false) {
  if (busy || !selected.length) return;
  const names = el("files").accept.split(",");
  const valid = selected.filter(file => folder ? design.test(file.name)
    : file.name.toLowerCase() === "sdkconfig" || names.some(ext => file.name.toLowerCase().endsWith(ext)));
  if (!valid.length) { status(folder ? "文件夹中未找到支持的 EDA 文件。" : "没有可用的附件，请检查文件类型。", true); return; }
  const newNames = new Set();
  for (const file of valid) {
    const name = file.webkitRelativePath || file.name;
    if (newNames.has(name)) {
      status("同批附件中存在同名文件 " + name + "，请分别命名后再上传。", true);
      return;
    }
    newNames.add(name);
  }
  if (valid.length > 160 || valid.reduce((sum, file) => sum + file.size, 0) > 48 * 1024 * 1024) {
    status("一次最多选择 160 个文件，合计不超过 48 MiB。", true);
    return;
  }
  setBusy(true);
  status("正在核对附件…");
  try {
    for (const file of valid) await addFile(file, file.webkitRelativePath || file.name, null, pairVersion);
    const skipped = selected.length - valid.length;
    status(skipped ? "已跳过 " + skipped + " 个无关或不支持的文件。" : "");
  } catch (error) {
    status("读取附件失败 · " + error.message, true);
  } finally {
    renderFiles();
    showIdentity();
    setBusy(false);
    if (!studio.inOverlay() && valid.some(file => /\.(csv|pdf|jpe?g|png|webp)$/i.test(file.name))) studio.panel(true, "files", false);
  }
}

function projectKind(path) {
  const parts = path.toLowerCase().split("/");
  const base = parts.pop();
  if (path.length > 450 || parts.some(p => p.startsWith(".") || ["node_modules", "__pycache__", "venv"].includes(p))
      || base.startsWith(".") || /(?:^|[_.-])(?:secrets?|credentials?|private[_-]?key|passwords?|tokens?)(?:[_.-]|$)/.test(base)) return "";
  if (design.test(base) || /\.(ioc|ld|dts|dtsi)$/.test(base)) return "工程与配置";
  if (/\.(elf|axf|map)$/.test(base)) return "调试映像";
  if (/\.(jsonl|dump|crash|log|snapshot\.json|csv)$/.test(base)) return "日志与波形";
  if (/\.(c|cpp|h|hpp|ino)$/.test(base)) {
    return parts.some(p => /^(drivers|libraries|cmsis|third[_-]?party|middlewares?|vendor|build|hal|sdk|frameworks|freertos|esp-idf)$/.test(p))
      ? "依赖源码" : "应用源码";
  }
  if (base === "sdkconfig" || /\.(conf|ini)$/.test(base)) return "其他配置";
  return "";
}

function chooseProject(selected) {
  if (busy || !selected.length) return;
  const dialog = el("projectPicker");
  const entries = [];
  for (const file of selected) {
    const path = file.webkitRelativePath || file.name;
    const kind = projectKind(path);
    if (kind && file.size > 0) entries.push({path, file, kind, selected: ["工程与配置","应用源码"].includes(kind)});
  }
  if (!entries.length) return status("工程目录未找到支持的设计、固件、日志或调试文件。", true);
  if (entries.every(entry => design.test(entry.file.name))) return addFiles(entries.map(e => e.file), true);
  const size = n => n >= 1048576 ? (n / 1048576).toFixed(1) + " MiB" : n >= 1024 ? (n / 1024).toFixed(1) + " KiB" : n + " B";
  let kind = "", page = 0, filtered = [];
  const limit = 60;
  const buttons = new Map();
  const search = el("projectSearch"), group = el("projectTypes"), list = el("projectFiles");
  entries.sort((a, b) => Number(b.selected) - Number(a.selected) || a.path.localeCompare(b.path, "zh"));
  el("projectInfo").textContent = (entries[0].path.split("/")[0] || "本地工程") + " · 识别 " + entries.length
    + " 个文件，跳过 " + (selected.length - entries.length) + " 个。先在本机筛选，点「分析故障」才会提交。";
  el("projectRam").checked = el("memoryOnlySoftware").checked;
  const folderName = entries[0].path.split("/")[0].trim().replace(/\s+/g, " ");
  studio.suggestFolder(folderName);
  search.value = "";
  group.replaceChildren();
  for (const name of ["", ...new Set(entries.map(e => e.kind))]) {
    const count = name ? entries.filter(e => e.kind === name).length : entries.length;
    const control = button((name || "全部") + " " + count, () => { kind = name; filter(); });
    buttons.set(name, control);
    group.append(control);
  }
  function update() {
    const chosen = entries.filter(e => e.selected);
    const bytes = chosen.reduce((total, e) => total + e.file.size, 0);
    const full = bytes > 48 * 1048576 || chosen.length > 160;
    el("addProject").disabled = full || !chosen.length;
    el("projectStatus").textContent = "已选 " + chosen.length + " 项 · " + size(bytes)
      + (full ? "，请缩减到 160 项、48 MiB 以内" : "");
    el("projectStatus").classList.toggle("warning", full);
  }
  function draw() {
    list.replaceChildren();
    const fragment = document.createDocumentFragment();
    for (const entry of filtered.slice(page * limit, (page + 1) * limit)) {
      const row = node("label");
      const box = node("input");
      box.type = "checkbox";
      box.checked = entry.selected;
      box.onchange = () => { entry.selected = box.checked; update(); };
      row.append(box, node("span", entry.path), node("small", size(entry.file.size)));
      fragment.append(row);
    }
    if (!filtered.length) fragment.append(node("p", "没有匹配的文件。"));
    list.append(fragment);
    list.scrollTop = 0;
    el("projectCount").textContent = "筛选结果 " + filtered.length + " 项";
    el("projectPage").textContent = (page + 1) + " / " + Math.max(1, Math.ceil(filtered.length / limit));
    el("projectPage").parentElement.hidden = filtered.length <= limit;
    el("projectPrev").disabled = page === 0;
    el("projectNext").disabled = (page + 1) * limit >= filtered.length;
    update();
  }
  function filter() {
    const query = search.value.trim().toLowerCase();
    for (const [id, control] of buttons) control.setAttribute("aria-pressed", String(id === kind));
    filtered = entries.filter(e => (!kind || e.kind === kind) && e.path.toLowerCase().includes(query));
    page = 0;
    draw();
  }
  search.oninput = filter;
  el("projectMark").onclick = () => { for (const e of filtered) e.selected = true; draw(); };
  el("projectClear").onclick = () => { for (const e of filtered) e.selected = false; draw(); };
  el("projectPrev").onclick = () => { page--; draw(); };
  el("projectNext").onclick = () => { page++; draw(); };
  el("cancelProject").onclick = () => dialog.close();
  el("addProject").onclick = async () => {
    const chosen = entries.filter(e => e.selected).map(e => e.file);
    el("addProject").disabled = true;
    try { await studio.useFolder(folderName); }
    catch (error) {
      el("projectStatus").textContent = error.message;
      el("addProject").disabled = false;
      return;
    }
    if (!dialog.open) return;
    el("memoryOnlySoftware").checked = el("projectRam").checked;
    dialog.close();
    addFiles(chosen);
  };
  dialog.onclose = () => {
    list.replaceChildren();
    group.replaceChildren();
    search.oninput = null;
    for (const id of ["projectMark", "projectClear", "projectPrev", "projectNext", "cancelProject", "addProject"]) el(id).onclick = null;
  };
  filter();
  dialog.showModal();
  search.focus();
}

for (const id of ["files", "folder"]) {
  el(id).onchange = e => {
    const selected = Array.from(e.target.files);
    e.target.value = "";
    if (id === "folder") chooseProject(selected);
    else addFiles(selected);
  };
}
const dropZone = el("dropZone");
for (const type of ["dragover", "drop"]) {
  window.addEventListener(type, e => {
    if (e.dataTransfer.types.includes("Files")) e.preventDefault();
  });
}
dropZone.ondragover = e => {
  e.preventDefault();
  if (!busy) dropZone.classList.add("dragging");
};
dropZone.ondragleave = e => {
  if (!dropZone.contains(e.relatedTarget)) dropZone.classList.remove("dragging");
};
dropZone.ondrop = e => {
  e.preventDefault();
  dropZone.classList.remove("dragging");
  addFiles(Array.from(e.dataTransfer.files));
};

/* Draft ROI coordinates belong to the open dialog until explicitly applied. */
const roiDialog = el("roiDialog"), image = el("roiImage"), box = el("roiBox");
let roiEntry, draft, origin;
function drawBox(coords) {
  draft = coords;
  box.setAttribute("visibility", draft ? "visible" : "hidden");
  el("roiApply").disabled = !draft || draft[2] - draft[0] <= .01 || draft[3] - draft[1] <= .01;
  if (!draft) return;
  const [x, y, right, bottom] = draft;
  box.setAttribute("x", x);
  box.setAttribute("y", y);
  box.setAttribute("width", right - x);
  box.setAttribute("height", bottom - y);
}
function openRoi(name, entry) {
  roiEntry = entry;
  el("roiTitle").textContent = "框选 ROI · " + name;
  image.src = URL.createObjectURL(entry.file);
  drawBox(entry.box);
  roiDialog.showModal();
}
function position(e) {
  const rect = image.getBoundingClientRect();
  const clamp = n => Math.min(1, Math.max(0, n));
  return [clamp((e.clientX - rect.left) / rect.width), clamp((e.clientY - rect.top) / rect.height)];
}
image.onpointerdown = e => {
  if (!e.isPrimary || e.button !== 0) return;
  image.setPointerCapture(e.pointerId);
  origin = position(e);
  drawBox(null);
};
image.onpointermove = e => {
  if (!origin || !e.isPrimary) return;
  const [x, y] = position(e);
  drawBox([Math.min(origin[0], x), Math.min(origin[1], y), Math.max(origin[0], x), Math.max(origin[1], y)]);
};
image.onlostpointercapture = () => { origin = null; };
el("roiForm").onsubmit = e => {
  e.preventDefault();
  if (e.submitter !== el("roiApply") || el("roiApply").disabled) return;
  roiEntry.box = draft;
  roiDialog.close();
  renderFiles();
};
el("roiClear").onclick = () => {
  delete roiEntry.box;
  roiDialog.close();
  renderFiles();
};
el("roiCancel").onclick = () => roiDialog.close();
roiDialog.onclose = () => {
  URL.revokeObjectURL(image.src);
  image.removeAttribute("src");
  origin = draft = roiEntry = null;
};

/* Keep the pairing alive for later batches and explicit selection receipts. */
const pairStatus = el("pairStatus");
let countdown, expiresAt;
function connection(text, state = "") {
  el("connection").textContent = text;
  el("openClient").classList.toggle("connected", state === "online");
  el("openClient").querySelector("span").textContent = state === "online" ? "同步 EDA" : "连接 EDA";
  el("connection").className = "connection " + state;
}
function updateClock() {
  const seconds = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
  el("countdown").textContent = "剩余 " + Math.floor(seconds / 60) + ":" + String(seconds % 60).padStart(2, "0");
}
function stopClock() {
  clearInterval(countdown);
  el("pairInfo").hidden = true;
}
el("copyCode").onclick = async () => {
  try {
    await navigator.clipboard.writeText(pairCode);
    el("copyCode").textContent = "已复制";
  } catch {
    window.getSelection().selectAllChildren(el("pairCode"));
    pairStatus.textContent = "已选中连接码，请手动复制。";
  }
};
let directClient = false;
let clientExpiry, syncedAtRound = -1;
function releaseBinding(code) {
  if (!code) return;
  fetch("/api/client/disconnect", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({code}), keepalive: true
  }).catch(() => {}); // The server also expires abandoned connections.
}
function detachClient(message) {
  if (!directClient) return;
  clearTimeout(clientExpiry);
  releaseBinding(pairCode);
  directClient = false;
  pairCode = "";
  el("disconnectClient").hidden = true;
  connection("未连接");
  pairStatus.textContent = message || "";
}
el("disconnectClient").onclick = () => {
  pairVersion++;
  detachClient("已断开直连。已同步的文件仍可用于分析，EDA 工程保持打开。");
};
window.addEventListener("pagehide", event => {
  if (!event.persisted && directClient) releaseBinding(pairCode);
});
const clientDialog = el("clientDialog");
const clientWindow = el("clientWindow");
const clientStatus = el("clientStatus");
let listing = 0;

async function listClientWindows() {
  const generation = ++listing;
  clientStatus.className = "hint";
  clientStatus.textContent = "正在检查本机客户端…";
  clientWindow.replaceChildren(new Option("正在查找工程…", ""));
  clientWindow.disabled = el("syncClient").disabled = el("refreshClient").disabled = true;
  try {
    const {projects} = await post("/api/client/projects", {}, AbortSignal.timeout(17000));
    if (generation !== listing) return;
    clientWindow.replaceChildren();
    for (const [index, item] of projects.entries()) {
      clientWindow.add(new Option((index + 1) + " · " + item.title + (item.hidden ? "（后台窗口）" : ""), item.id));
    }
    if (projects.length) {
      clientWindow.disabled = el("syncClient").disabled = false;
      clientStatus.textContent = "找到 " + projects.length + " 个窗口。请确认工程，多板工程需先激活目标图页。";
    } else {
      clientWindow.add(new Option("未发现已打开的工程", ""));
      clientStatus.textContent = "请在桌面客户端打开目标工程后刷新，或使用扩展配对。";
    }
  } catch (error) {
    if (generation !== listing) return;
    clientWindow.replaceChildren(new Option("暂不可连接", ""));
    clientStatus.textContent = error.message;
    clientStatus.className = "error";
  } finally {
    if (generation === listing) el("refreshClient").disabled = false;
  }
}

el("openClient").onclick = () => {
  if (busy || receiving) return;
  el("clientDemo").checked = sessionSource === "synthetic";
  el("clientDemo").disabled = rounds > 0 || sessionSource === "synthetic";
  clientDialog.showModal();
  listClientWindows();
};
el("refreshClient").onclick = listClientWindows;
el("closeClient").onclick = () => clientDialog.close();
clientDialog.addEventListener("cancel", event => { if (receiving) event.preventDefault(); });
clientDialog.addEventListener("close", () => { listing++; });

el("syncClient").onclick = async () => {
  if (busy || receiving || !clientWindow.value) return;
  const version = ++pairVersion;
  const synthetic = el("clientDemo").checked;
  el("clientDemo").disabled = true;
  detachClient();
  let pendingCode;
  stopClock();
  pairCode = "";
  directClient = false;
  receiving = true;
  setBusy(true);
  connection("读取中", "pending");
  clientStatus.className = "hint";
  clientStatus.textContent = "正在读取原理图和 PCB，请暂时不要切换 EDA 图页…";
  const buttons = [clientWindow, el("syncClient"), el("refreshClient"), el("closeClient")];
  for (const field of buttons) field.disabled = true;
  try {
    const batch = await post("/api/client/sync", {window: clientWindow.value}, AbortSignal.timeout(145000));
    pendingCode = batch.code;
    const expires = Date.now() + batch.seconds * 1000;
    if (version !== pairVersion) return;
    if ([...edaMeta.values()].some(info => info.projectUuid && batch.project.projectUuid &&
        (info.projectUuid !== batch.project.projectUuid ||
          (info.boardName && batch.project.boardName && info.boardName !== batch.project.boardName)))) {
      throw Error("当前诊断已关联其他工程或板号。请新建诊断后再连接。");
    }
    const staged = [];
    for (let i = 0; i < batch.count; i++) {
      const item = await post("/api/eda/receive", {code: batch.code});
      if (version !== pairVersion) return;
      if (!item.data || !item.identity || item.identity.projectUuid !== batch.project.projectUuid) {
        throw Error("收到的图页不完整或工程不一致，请重新同步。");
      }
      const bytes = Uint8Array.from(atob(item.data), c => c.charCodeAt(0));
      staged.push({file: new File([bytes], item.name), identity: item.identity});
      await post("/api/eda/ack", {code: batch.code, ids: [item.id]});
      clientStatus.textContent = "已接收 " + (i + 1) + " / " + batch.count + " 个图页";
    }
    if (version !== pairVersion) return;
    const incoming = new Set(staged.map(x => x.identity.documentUuid));
    for (const [key, info] of edaMeta) {
      if (info.projectUuid === batch.project.projectUuid && !incoming.has(info.documentUuid)) removeFile(key);
    }
    for (const entry of staged) await addFile(entry.file, entry.file.name, entry.identity, version);
    if (version !== pairVersion) return;
    pairCode = batch.code;
    directClient = true;
    pendingCode = "";
    syncedAtRound = rounds;
    el("disconnectClient").hidden = false;
    clientExpiry = setTimeout(() => {
      if (version === pairVersion) detachClient("直连已过期。请重新同步并分析，再定位。");
    }, Math.max(0, expires - Date.now()));
    if (synthetic) {
      sessionSource = "synthetic";
      renderDemo();
    }
    renderFiles();
    showIdentity();
    connection("已直连", "online");
    pairStatus.textContent = (batch.project.boardName || "当前工程") + " · 已同步 " + staged.length +
      " 个图页，可分析并反向定位。修改设计后请重新同步。";
    clientDialog.close();
    status(pairStatus.textContent);
  } catch (error) {
    if (version !== pairVersion) return;
    connection("未连接");
    clientStatus.className = "error";
    clientStatus.textContent = pairStatus.textContent = error.message;
  } finally {
    if (pendingCode) releaseBinding(pendingCode);
    for (const field of buttons) field.disabled = false;
    el("clientDemo").disabled = rounds > 0 || sessionSource === "synthetic";
    if (version === pairVersion) {
      receiving = false;
      setBusy(false);
    }
  }
};

el("pair").onclick = async () => {
  detachClient();
  const version = ++pairVersion;
  stopClock();
  pairCode = "";
  connection("配对中", "pending");
  pairStatus.textContent = "正在获取连接码…";
  try {
    const start = await post("/api/eda/start", {});
    if (version !== pairVersion) return;
    pairCode = start.code;
    el("pairCode").textContent = pairCode;
    el("copyCode").textContent = "复制连接码";
    el("pairInfo").hidden = false;
    expiresAt = Date.now() + (start.seconds || 180) * 1000;
    updateClock();
    countdown = setInterval(updateClock, 1000);
    pairStatus.textContent = "等待 EDA 发送图页…";
    while (version === pairVersion) {
      await new Promise(resolve => setTimeout(resolve, 1500));
      if (version !== pairVersion) return;
      if (busy) continue;
      const result = await post("/api/eda/receive", {code: pairCode});
      if (version !== pairVersion) return;
      if (busy) continue;  // No ack yet. The same document will be offered again.
      if (!result.pending) {
        receiving = true;
        el("analyze").disabled = true;
        const bytes = Uint8Array.from(atob(result.data), c => c.charCodeAt(0));
        await addFile(new File([bytes], result.name), result.name, result.identity, version);
        if (version !== pairVersion) return;
        renderFiles();
        showIdentity();
        connection("接收中", "online");
        await post("/api/eda/ack", {code: pairCode, ids: [result.id]});
        if (version !== pairVersion) return;
        pairStatus.textContent = "已收到 " + result.name + " · 剩余 " + result.remaining + " 个图页";
      }
      receiving = false;
      el("analyze").disabled = busy;
      if (result.batch_done && !result.remaining && (!result.pending || !el("pairInfo").hidden)) {
        stopClock();
        connection("已接收", "online");
        if (result.project) showIdentity([result.project]);
        pairStatus.textContent = "本批图页已接收，可分析或继续同步。";
      }
      if (result.expires_in !== undefined) {
        expiresAt = Date.now() + result.expires_in * 1000;
        if (result.expires_in <= 0) throw Error("连接码已过期，请重新连接。");
      }
    }
  } catch (error) {
    if (version !== pairVersion) return;
    stopClock();
    pairCode = "";
    connection("未连接");
    pairStatus.textContent = error.message;
  } finally {
    if (version === pairVersion) {
      receiving = false;
      el("analyze").disabled = busy;
    }
  }
};

async function locateInEda(hypothesis, feedback, control, round, targetDomain = "") {
  if (!pairCode || round !== rounds) {
    feedback.textContent = !pairCode ? "请先直连客户端或使用扩展配对。" : "历史轮次无法定位，请查看最新诊断。";
    return;
  }
  const loc = hypothesis.location || {}, code = pairCode, version = pairVersion;
  if (directClient && round <= syncedAtRound) {
    feedback.textContent = "工程刚刚同步，请先分析当前文件，再从新报告定位。";
    return;
  }
  control.disabled = true;
  try {
    const request = {
      code, session_id: sessionId, round,
      documentUuid: loc.document_uuid || "", documentType: loc.document_type || null,
      ref: loc.ref || "", net: loc.net || "", pin: loc.pin || "", objectIds: loc.object_ids || [],
      summary: hypothesis.category + " · " + (loc.label || "")
    };
    if (targetDomain && loc.ref) {
      // Resolve the designator again on the chosen drawing. Never reuse an ID from the other side.
      Object.assign(request, {targetDomain, documentUuid: "", documentType: null,
        objectIds: [], net: "", pin: ""});
    }
    if (directClient) {
      feedback.textContent = "正在核对目标图页和选中对象…";
      const result = await post("/api/client/locate", request, AbortSignal.timeout(52000));
      if (version !== pairVersion || !feedback.isConnected || round !== rounds) {
        feedback.textContent = "会话已更新，未确认本次定位。";
        return;
      }
      const side = targetDomain === "SCH" ? "原理图 · " : targetDomain === "PCB" ? "PCB · " : "";
      feedback.textContent = result.state === "selected"
        ? "EDA 已确认选中 " + side + (loc.ref || loc.net || "目标图元") + "。" : (result.detail || "未能核实选中状态。");
      return;
    }
    const {id} = await post("/api/eda/locate", request);
    feedback.textContent = "定位已排队，等待插件领取。";
    const until = Date.now() + 22000;
    while (Date.now() < until) {
      await new Promise(resolve => setTimeout(resolve, 850));
      if (version !== pairVersion || !feedback.isConnected || round !== rounds) {
        feedback.textContent = "会话已更新，未确认本次定位。";
        return;
      }
      const receipt = await post("/api/eda/locate-status", {code, id}, AbortSignal.timeout(3500));
      if (receipt.state === "delivered") feedback.textContent = "插件已收到，等待 EDA 选中对象。";
      if (receipt.state === "selected") {
        feedback.textContent = "EDA 已确认选中 " + (loc.ref || loc.net || "目标图元") + "。";
        return;
      }
      if (["expired", "failed"].includes(receipt.state)) {
        feedback.textContent = receipt.detail || "未能在目标图页选中对象。";
        return;
      }
    }
    feedback.textContent = "尚未收到选中回执。请检查 EDA 连接，或更新至 0.4.0 扩展。";
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    control.disabled = false;
  }
}

/* Engineering review */
const riskGroups = [
  ["网表不一致", "net_mismatches"], ["焊盘网络缺失", "pin_side_missing"],
  ["未布通网络", "unrouted_nets"], ["疑似开路", "possible_open_nets"],
  ["近似网名拼写", "similar_nets"], ["I²C 上拉 / 控制脚悬空", "functional_risks"],
  ["关键路径 DNP", "critical_dnp"], ["去耦缺失", "decoupling_missing"],
  ["去耦过远", "decoupling_far"], ["供电细走线", "narrow_power_traces"],
  ["单引脚网络", "single_pin_nets"], ["歧义位号", "ambiguous_refs"],
  ["未解析引脚", "unresolved_pins"]
];

function riskText(item) {
  if (typeof item !== "object" || !item) return String(item);
  const parts = [];
  const ref = item.ref || item.ic;
  if (ref) parts.push([ref, item.pin || item.ic_pin].filter(Boolean).join("."));
  if (item.schematic_net) parts.push("原理图 " + item.schematic_net + " / PCB " + (item.pcb_net || "未连接"));
  if (item.net_a) parts.push(item.net_a + " ↔ " + item.net_b);
  if (item.net) parts.push(item.net);
  if (item.nearest_cap) parts.push("最近电容 " + item.nearest_cap);
  for (const [key, value] of Object.entries(item)) {
    if (value == null) continue;
    if (key.startsWith("distance_")) parts.push("距离 " + value + " " + key.slice(9));
    if (key.startsWith("min_width_")) parts.push("最小线宽 " + value + " " + key.slice(10));
  }
  const links = item.nets || item.pins || item.pads;
  if (Array.isArray(links)) parts.push(links.join("、"));
  if (item.note || item.reason) parts.push(item.note || item.reason);
  return parts.filter(Boolean).join(" · ") || JSON.stringify(item);
}

function consistencyPanel(data) {
  const panel = node("details", undefined, "consistency");
  const boards = data.per_board || [];
  let total = 0, unresolved = 0;
  for (const board of boards) {
    const section = node("section");
    const counts = board.counts || {};
    section.append(node("h4", [board.project, board.board].filter(Boolean).join(" / ") || "未命名板"),
      node("small", "原理图器件 " + (counts.schematic_components ?? "—") + " · PCB 器件 " + (counts.pcb_components ?? "—")));
    const found = node("div", undefined, "risks"), clear = [];
    for (const [label, key] of riskGroups) {
      const items = board[key];
      if (!Array.isArray(items)) continue;
      if (!items.length) { clear.push(label); continue; }
      if (key === "unresolved_pins") unresolved += items.length;
      else total += items.length;
      const group = node("details");
      group.append(node("summary", label + " · " + items.length));
      const list = node("ul");
      for (const item of items) list.append(node("li", riskText(item)));
      group.append(list);
      found.append(group);
    }
    section.append(node("strong", "已检出项", "warning"), found.children.length ? found : node("small", "无"));
    if (clear.length) section.append(node("strong", "未见异常项", "pass"), node("small", clear.join("、")));
    panel.append(section);
  }
  panel.prepend(node("summary", "工程一致性 · " + boards.length + " 块板 · " + total + " 项线索" +
    (unresolved ? " · " + unresolved + " 个引脚未解析" : "")));
  panel.append(node("small", "仅统计本次返回的检查项。未见异常仍需结合完整图页和实测确认。"));
  panel.open = false;
  return panel;
}

/* A separate evidence index per round keeps repeated E1 / E2 references local. */
function evidenceIndex(cards) {
  const index = node("details", undefined, "index");
  index.append(node("summary", "本轮证据索引 · " + cards.length + " 项"));
  const list = node("ul"), targets = new Map();
  for (const e of cards) {
    const item = node("li");
    item.tabIndex = -1;
    item.append(node("code", e.id), node("span", e.name));
    if (e.stale) item.append(node("small", "已失效 · 不参与确认", "warning"));
    if (e.sha256) item.append(node("small", "SHA-256 " + e.sha256));
    list.append(item);
    targets.set(e.id, item);
  }
  index.append(list);
  function references(ids) {
    const row = node("div", undefined, "actions refs");
    row.append(node("small", "引用证据"));
    for (const id of ids || []) {
      const item = targets.get(id);
      if (!item) { row.append(node("code", id)); continue; }
      const chip = button(id, () => {
        index.open = true;
        item.focus({preventScroll: true});
        item.scrollIntoView({block: "center"});
      }, "chip");
      chip.title = "查看 " + item.querySelector("span").textContent;
      row.append(chip);
    }
    return row;
  }
  return {index, references};
}

const statusLabels = {confirmed: "已验证结论", hypothesis: "待验证假设", ruled_out: "已排除", out_of_scope: "超出范围"};
const confidence = {high: "高", medium: "中", low: "低"};
function badge(value, type = "") {
  return node("span", value, "badge " + type);
}
function definitions(fields) {
  const dl = node("dl");
  for (const [label, text] of fields) dl.append(node("dt", label), node("dd", text));
  return dl;
}
function branchCards(ifTrue, ifFalse) {
  const dl = node("dl", undefined, "branchGrid");
  const yes = node("div", undefined, "branch yes");
  yes.append(node("dt", "若成立"), node("dd", ifTrue));
  const no = node("div", undefined, "branch no");
  no.append(node("dt", "若不成立"), node("dd", ifFalse));
  dl.append(yes, no);
  return dl;
}
function actionGrid(fields) {
  const dl = node("dl", undefined, "actionGrid");
  for (const [label, text, mod] of fields) {
    const item = node("div", undefined, "actionItem" + (mod ? " actionItem--" + mod : ""));
    item.append(node("dt", label), node("dd", text));
    dl.append(item);
  }
  return dl;
}
function checklist(items, references, round, evidence) {
  const section = node("section", undefined, "checks");
  const title = node("h3"), list = node("ol");
  const progressBar = node("div", undefined, "checkProgress");
  const progressFill = node("div", undefined, "checkProgressFill");
  progressBar.append(progressFill);
  for (const check of items) {
    const li = node("li");
    const label = node("label");
    const input = node("input");
    input.type = "checkbox";
    input.title = "手动标记检查进度，不会产生实测证据";
    label.append(input, node("span", check.instruction));
    const row = node("div", undefined, "row");
    const action = fieldDesk.action(check);
    const fill = button(action.label || "回填实测", () => fillCheck(check, round, input, evidence, action), "fillCheck");
    fill.id = "fillCheck-" + round + "-" + check.id;
    row.append(label, fill);
    li.append(row, branchCards(check.expected_if_true, check.expected_if_false),
      references(check.evidence));
    list.append(li);
  }
  section.append(title, progressBar, list);
  fieldDesk.bind(section, list, round, items, title, progressFill);
  return section;
}

function codeWindow(snippet, start, end = start) {
  const pre = node("pre", undefined, "sourceWindow");
  pre.tabIndex = 0;
  pre.setAttribute("aria-label", snippet.file + " 第 " + start + " 行附近的代码");
  for (const item of snippet.lines) {
    const hit = item.line >= start && item.line <= end;
    const row = node("span", undefined, hit ? "lineHit" : "");
    row.append(node("span", String(item.line)), document.createTextNode(item.text));
    pre.append(row);
  }
  return pre;
}

function crashPanel(sites, references, snippets) {
  const section = node("section", undefined, "crashPanel");
  const head = node("div", undefined, "row");
  head.append(node("h3", "崩溃地址定位"), node("small", sites.length + " 个地址"));
  section.append(head);
  for (const [index, site] of sites.entries()) {
    const item = node("details");
    item.open = index === 0;
    const line = node("summary");
    line.append(node("code", site.role + " " + site.address),
      node("strong", site.symbol + site.offset_hex),
      node("span", site.line ? site.source_file + ":" + site.line : "仅函数区间"));
    const ids = [site.runtime_id, site.map_evidence_id, site.source_id].filter(Boolean);
    const source = node("div", undefined, "frameSources");
    source.append(badge(site.build_id_match ? "构建编号匹配" : "构建版本待核对",
      site.build_id_match ? "profile" : "confidence"), node("small", site.map_file), references(ids));
    item.append(line, source);
    if (site.gnu_build_id) item.append(node("small", "GNU Build ID  " + site.gnu_build_id, "buildId"));
    const snippet = snippets[site.source_id + ":" + site.line + "-" + site.line];
    if (snippet?.lines?.length) {
      item.append(codeWindow(snippet, site.line), node("small", "同名源码对照，请核对源文件是否来自本次构建。"));
    } else if (site.line) {
      item.append(node("small", "行号来自调试映像。查看代码需提供同版本源文件。"));
    }
    if (["LR", "RA"].includes(site.role)) item.append(node("small", "返回地址用于还原调用关系，可能指向调用后的指令。"));
    section.append(item);
  }
  return section;
}

function candidate(h, references, images, snippets) {
  const card = node("section", undefined, "card card--" + (h.status || "hypothesis"));
  const loc = h.location || {};
  const tags = node("div", undefined, "actions");
  tags.append(badge(h.category), badge(statusLabels[h.status] || h.status, h.status),
    badge("置信度 " + (confidence[h.confidence] || h.confidence), "confidence"));
  card.append(tags, node("h4", loc.label || h.category), node("p", h.observation), references(h.evidence),
    actionGrid([
      ["反证", h.counter_evidence, "counter"],
      ["本板处理", h.repair, "repair"],
      ["改版对策", h.revision, "revision"],
      ["复测验收", h.verify, "verify"]
    ]));
  if (h.as_built) card.append(node("p", "实物登记 · " + h.as_built.target + " 已由 " +
    h.as_built.before + " 改为 " + h.as_built.after + "，请按改后状态复核。", "physicalNote"));
  const origin = rounds;
  if (h.repair) card.append(button("记为返修建议", () => repairs.suggest(h, origin), "quiet planRepair"));
  if (Array.isArray(loc.software) && loc.software.length) {
    const swWrap = node("details", undefined, "record");
    const summaryParts = loc.software.map(s => {
      const ln = s.line_end && s.line_end !== s.line_start ? "L" + s.line_start + "-" + s.line_end : "L" + s.line_start;
      return (s.file || s.evidence_id) + ":" + ln + (s.function ? " (" + s.function + ")" : "");
    });
    swWrap.append(node("summary", "查看源码/日志定位 · " + summaryParts.join("；")));
    for (const s of loc.software) {
      const key = s.evidence_id + ":" + s.line_start + "-" + (s.line_end || s.line_start);
      const snip = snippets && snippets[key];
      if (snip && Array.isArray(snip.lines) && snip.lines.length) {
        swWrap.append(node("small", s.file || s.evidence_id), codeWindow(snip, s.line_start, s.line_end));
      } else {
        swWrap.append(node("small", (s.file || s.evidence_id) + " 第 " + s.line_start + " 行" + (s.peripheral ? " · " + s.peripheral : "")));
      }
    }
    card.append(swWrap);
  }
  for (const image of images) {
    if (!h.evidence.includes(image.id)) continue;
    const img = node("img", undefined, "roi");
    img.alt = image.name;
    img.src = "data:image/jpeg;base64," + image.data;
    card.append(img);
  }
  if (loc.ref || loc.pin || loc.net || loc.object_ids?.length) {
    const feedback = node("small");
    feedback.setAttribute("role", "status");
    const round = rounds;
    let target;
    const types = new Set([...edaMeta.values()].map(meta => meta.documentType));
    if (loc.ref && types.has(1) && types.has(3)) {
      target = node("select", undefined, "edaTarget");
      target.setAttribute("aria-label", "选择 " + loc.ref + " 的定位图页");
      target.append(new Option("按报告定位", ""), new Option("原理图 · " + loc.ref, "SCH"),
        new Option("PCB · " + loc.ref, "PCB"));
      target.onchange = () => { feedback.textContent = ""; };
      card.append(target);
    }
    const control = button("在嘉立创 EDA 中定位高亮", async () => {
      if (target) target.disabled = true;
      try { await locateInEda(h, feedback, control, round, target?.value); }
      finally { if (target) target.disabled = false; }
    }, "edaLocateBtn");
    card.append(control, feedback);
  }
  return card;
}

function changeLine(changes, report) {
  const row = node("div", undefined, "changeLine");
  const updates = [
    ["added", "新增"], ["removed", "移除"], ["settings_changed", "更新条件"]
  ].flatMap(([key, verb]) => {
    const names = changes[key] || [];
    return names.length ? [verb + " " + names.slice(0, 3).join("、") +
      (names.length > 3 ? " 等 " + names.length + " 项" : "")] : [];
  });
  if (changes.board_changed) updates.push("目标板已切换");
  if (changes.previous_status !== report.conclusion_status) {
    updates.push(statusLabels[changes.previous_status] + " → " + statusLabels[report.conclusion_status]);
  }
  row.append(node("strong", "对比第 " + changes.previous_round + " 轮"),
    node("span", updates.join(" · ") || "附件与设置未变"));
  return row;
}

function timelinePanel(t, references) {
  const card = node("section", undefined, "timelinePanel");
  const heading = node("div", undefined, "row");
  const name = {"linked":"已对齐", "partial":"部分匹配", "unmatched":"未匹配", "invalid":"需重选", "unlinked":"仅波形"};
  heading.append(node("h3", "复位时序"), badge(name[t.status] || "未匹配", t.status === "linked" ? "profile" : "confidence"));
  const fields = ["start_ms", "end_ms", "width_us", "rail_min_V", "dip_sample_ms", "boot_line", "boot_log_ms", "boot_ms", "delay_ms"];
  const save = button("导出时序 CSV", () => {
    const rows = t.events.map(e => fields.map(k => Number.isFinite(e[k]) ? e[k] : ""));
    const raw = [fields, ...rows].map(row => row.join(",")).join("\r\n");
    download("Board-Agent-" + t.wave_id + "-reset.csv", raw, "text/csv;charset=utf-8");
  }, "saveTimeline");
  if (t.events.length) heading.append(save);
  card.append(heading);
  const sites = [t.wave_id, t.log_id].filter(Boolean);
  const line = node("div", undefined, "frameSources");
  line.append(references(sites));
  if (t.log_id && t.offset_ms != null) {
    line.append(node("small", "日志平移 " + (t.offset_ms > 0 ? "+" : "") + t.offset_ms + " ms · 允许延迟 " +
      t.max_delay_ms + " ms · 匹配 " + t.matched + " / " + t.count));
  }
  card.append(line);
  if (t.events.length) {
    const group = node("div", undefined, "timingRows");
    const fmt = v => v == null ? "—" : v + " ms";
    for (const [index, event] of t.events.entries()) {
      const row = node("details");
      const brief = node("summary");
      const label = (caption, value) => {
        const cell = node("span");
        cell.append(node("small", caption), node("strong", value));
        brief.append(cell);
      };
      label("复位 " + String(index + 1).padStart(2, "0"), fmt(event.start_ms));
      label("邻域最低", event.rail_min_V == null ? "—" : event.rail_min_V + " V");
      label("释放时刻", event.clipped_end ? "超出窗口" : fmt(event.end_ms));
      label("启动延迟", event.delay_ms == null ? event.reason || "—" : fmt(event.delay_ms));
      row.append(brief);
      const parts = [];
      if (event.clipped_start || event.clipped_end) parts.push("窗口截断，脉宽不完整");
      else parts.push("低电平持续约 " + event.width_us + " µs");
      if (event.dip_delta_ms != null) {
        parts.push(event.dip_delta_ms === 0 ? "电压首个低值与复位在同一采样点"
          : "首个电压低值比复位拉低" + (event.dip_delta_ms < 0 ? "早 " : "晚 ") + fmt(Math.abs(event.dip_delta_ms)));
      }
      if (event.boot_line) parts.push("日志第 " + event.boot_line + " 行，" + fmt(event.boot_log_ms) +
        " → 波形时基 " + fmt(event.boot_ms));
      row.append(node("p", parts.join("。") + "。"));
      group.append(row);
    }
    card.append(group);
  }
  card.append(node("small", t.note, "timelineNote"));
  return card;
}

function signalRows(signals, references, round) {
  const wrap = node("section", undefined, "signalRows");
  wrap.setAttribute("aria-label", "波形复算结果");
  const deck = node("div", undefined, "signals");
  for (const wave of signals) {
    const line = node("div", undefined, "signalRow");
    const id = node("div", undefined, "signalId");
    const ref = references([wave.id]);
    const title = node("div", undefined, "row");
    title.append(ref, node("strong", wave.task.toUpperCase()));
    id.append(title, node("small", wave.name));
    title.append(button("对比波形", () => waveCompare.open(round, wave.id), "compareFromReport"));
    if (wave.selected_window) id.append(node("small", wave.selected_window.join(" ～ ") + " " + wave.time_unit));
    id.title = [wave.channel, wave.secondary_channel, wave.samples + " 点",
      wave.sample_rate_Hz && "采样间隔中位数对应 " + wave.sample_rate_Hz + " Hz"].filter(Boolean).join(" · ");
    const values = node("dl", undefined, "signalValues");
    for (const metric of wave.readings) {
      const cell = node("div");
      const value = node("dd", metric.value);
      if (metric.unit) value.append(node("small", " " + metric.unit));
      cell.append(node("dt", metric.label), value);
      values.append(cell);
    }
    if (!wave.readings.length) values.append(node("small", "未提取到稳定的协议特征"));
    line.append(id, values);
    deck.append(line);
  }
  if (signals.length > 3) {
    const details = node("details");
    details.append(node("summary", "波形读数 · " + signals.length + " 份"), deck);
    wrap.append(details);
  } else wrap.append(deck);
  return wrap;
}

function factDetails(facts, references) {
  const details = node("details", undefined, "record factDetails");
  details.append(node("summary", "规则引用的事实 · " + facts.length + " 项"));
  const names = {static_intent: "固件配置", physical_measured: "波形实测", runtime_log: "运行记录",
    controlled_retest: "受控复测"};
  for (const fact of facts) {
    const row = node("div");
    const target = fact.target?.peripheral || "";
    const value = typeof fact.value === "object" ? JSON.stringify(fact.value, null, 2) : String(fact.value);
    row.append(node("strong", [fact.fact_id, names[fact.trust_level] || fact.type, target].filter(Boolean).join(" · ")),
      node("small", fact.type), node("pre", [value, fact.unit].filter(Boolean).join(" ")), references(fact.evidence_ids));
    details.append(row);
  }
  return details;
}

function show(result, descriptionText) {
  const r = result.report, trace = r.model_trace || {};
  const boards = result.consistency?.per_board || [];
  const warnings = result.warnings || [], evidence = result.evidence || [];
  const {index, references} = evidenceIndex(evidence);
  const history = el("history");
  if (!rounds) history.replaceChildren();
  else {
    history.lastElementChild.open = false;
    history.querySelector(".nextDemo")?.remove();
  }
  rounds = result.round || rounds + 1;
  const article = node("details", undefined, "round");
  article.open = true;
  article.dataset.round = rounds;
  const engine = result.engine || trace.mode;
  const view = r.diagnostic || {};
  const info = engine === "offline" ? "离线计算 · " + (result.trace?.length || 0) + " 步"
    : [engine === "agent_loop" ? "Agent 联合诊断" : engine === "scoped_model" ? "本机诊断 · 模型限读" : engine, trace.provider, trace.model].filter(Boolean).join(" · ");
  const heading = node("summary");
  heading.append(node("span", "第 " + rounds + " 轮"),
    node("span", view.title || r.summary.slice(0, 54), "collapsedTitle"), node("small", info));
  article.append(heading);
  if (descriptionText) {
    const question = node("div", undefined, "questionBlock");
    const prompt = node("div", descriptionText, "userPrompt");
    question.append(prompt);
    const docs = evidence.filter(e => e.sha256);
    if (docs.length) {
      const bar = node("div", undefined, "promptFiles");
      for (const e of docs.slice(0, 2)) {
        const file = node("span", undefined);
        file.append(studio.icon("clip"), node("span", e.name));
        file.title = e.name;
        bar.append(file);
      }
      if (docs.length > 2) bar.append(node("small", "另 " + (docs.length - 2) + " 份"));
      question.append(bar);
    }
    article.append(question);
  }
  const byline = node("div", undefined, "responseHead");
  const avatar = node("span", undefined, "tinyLogo");
  avatar.append(studio.icon("wave"));
  byline.append(avatar, node("strong", "Board Agent"));
  article.append(byline);
  const traceItems = result.trace || trace.tool_calls || [];
  if (traceItems.length) {
    const tools = node("details", undefined, "toolHistory");
    const summary = node("summary", traceItems.length + " 步工具记录");
    const steps = node("ol");
    steps.append(...traceItems.map(traceStep));
    tools.append(summary, steps);
    article.append(tools);
  }
  const hero = node("div", undefined, "reportHero reportHero--" + (r.conclusion_status || "hypothesis"));
  const tags = node("div", undefined, "actions");
  const isDemo = view.source === "synthetic" || result.source === "synthetic";
  const label = view.controlled_retest ? "受控复测通过"
    : view.observation_only ? "读数已核对，根因待验证" : statusLabels[r.conclusion_status] || r.conclusion_status;
  tags.append(badge(label, "conclusion " + r.conclusion_status));
  if (isDemo) tags.append(badge("模拟数据", "profile"));
  if (view.board) tags.append(badge("板号 " + view.board, "confidence"));
  const alerts = warnings.filter(w => !(isDemo && w.includes("source=synthetic")));
  const metrics = node("div", undefined, "metrics");
  for (const [label, items, cls] of [
    ["候选原因", r.hypotheses, "metric-hypotheses"],
    ["下一步检查", r.checks, "metric-checks"],
    ["告警", alerts, "metric-warnings"],
    ["证据", evidence, "metric-evidence"]
  ]) {
    const stat = node("div", undefined, cls + (items === alerts && items.length ? " warning" : ""));
    stat.append(node("strong", String(items.length)), node("small", label));
    metrics.append(stat);
  }
  hero.append(tags);
  if (view.title) hero.append(node("h3", view.title));
  const summary = engine !== "agent_loop" ? r.summary.replace(/^【[^】]+】/, "") : r.summary;
  hero.append(node("p", summary, "reportSummary"));
  if (view.changes) hero.append(changeLine(view.changes, r));
  if (r.checks?.[0]) {
    const first = node("div", undefined, "priorityCheck");
    first.append(node("strong", view.controlled_retest ? "后续验收" : "优先检查"), node("span", r.checks[0].instruction));
    const guideRound = rounds;
    first.append(button("引导排查 →", () => guidance.open(guideRound, 0), "startGuide"));
    hero.append(first);
  }
  hero.append(metrics);
  article.append(hero);
  if (view.inspection) article.append(inspectionDesk.receipt(view.inspection, engine));
  if (isDemo && demo && demo.stage < demo.steps.length) {
    const {id, stage, steps} = demo;
    const next = button("下一步  ·  " + steps[stage] + "  →", () => loadSample(id, stage + 1), "nextDemo");
    article.append(next);
  }
  if (view.crash_sites?.length) article.append(crashPanel(view.crash_sites, references, result.software_snippets || {}));
  if (view.signals?.length) article.append(signalRows(view.signals, references, rounds));
  for (const timeline of view.timelines || []) article.append(timelinePanel(timeline, references));
  for (const message of alerts) article.append(node("p", message, "warningBanner"));
  if (result.consistency) article.append(consistencyPanel(result.consistency));
  if (view.facts?.length) article.append(factDetails(view.facts, references));
  if (view.as_built) article.append(repairs.snapshot(view.as_built));
  const checksSection = checklist(r.checks, references, rounds, evidence);
  article.append(checksSection);
  guidance.register(rounds, r, evidence, checksSection);
  article.append(node("h3", "判读依据 · " + r.hypotheses.length));
  for (const h of r.hypotheses) article.append(candidate(h, references, result.roi_images || [], result.software_snippets || {}));
  if (!r.hypotheses.length) article.append(node("small", "现有证据不足以列出候选原因，请按检查清单补测。"));
  if (r.out_of_scope_notes?.length) {
    const lab = node("section", undefined, "labCard");
    const ul = node("ul");
    for (const note of r.out_of_scope_notes) ul.append(node("li", note));
    lab.append(node("h4", "当前证据的局限"), ul);
    article.append(lab);
  }
  article.append(index);
  history.append(article);
  showIdentity(boards);
  lastMarkdown = result.markdown || "";
  // Keep raw crops and snippets out of the hand-off file, including in memory-only mode.
  const {roi_images, software_snippets, ...exported} = result;
  lastJson = JSON.stringify(exported, null, 2);
  el("saveHistory").hidden = rounds < 2;
  el("saveHistory").textContent = "导出全部 " + rounds + " 轮";
  el("saveMd").hidden = !lastMarkdown;
  el("saveJson").hidden = false;
  el("analyze").setAttribute("aria-label", "根据补充证据重新分析");
  description.placeholder = "补充上轮问题的回答、新测点或返修后的读数…";
  el("roundLabel").textContent = "已完成 " + rounds + " 轮";
}

function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], {type}));
  const a = node("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
el("saveHistory").onclick = async () => {
  const control = el("saveHistory"), id = sessionId, count = rounds;
  control.disabled = true;
  try {
    const response = await fetch("/api/session/" + encodeURIComponent(id) + "/report.md");
    if (!response.ok) throw new Error("诊断历程读取失败，请从历史记录恢复会话后重试。");
    const body = await response.text();
    if (sessionId === id) download("Board-Agent-诊断历程-" + count + "轮.md", body, "text/markdown;charset=utf-8");
  } catch (err) { status(err.message, true); }
  finally { control.disabled = false; }
};
el("saveMd").onclick = () => download("Board-Agent-诊断报告.md", lastMarkdown, "text/markdown;charset=utf-8");
el("saveJson").onclick = () => download("Board-Agent-证据包.json", lastJson, "application/json;charset=utf-8");

/* The server currently emits a step after a tool returns. Keep the active
   request visible between events without predicting the next tool. */
function traceLine(state, title, text) {
  const item = node("li", undefined, state);
  const label = {running: "进行中", success: "成功", failed: "失败"}[state];
  item.append(badge(label, state), node("code", title), node("small", text));
  return item;
}
function traceStep(step) {
  const state = step.ok === false ? "failed" : step.ok === true ? "success" : "running";
  const source = step.provider === "offline" ? "本机预检" : "模型请求";
  const text = source + " · " + String(step.error || step.summary || "");
  return traceLine(state, step.tool, text.length > 240 ? text.slice(0, 240) + "…" : text);
}
async function streamReview(payload, signal) {
  const panel = el("tracePanel"), trace = el("trace");
  const active = traceLine("running", "联合诊断", "正在核对证据，等待工具返回…");
  trace.replaceChildren(active);
  panel.hidden = false;
  panel.querySelector("details").open = true;
  try {
    const res = await fetch("/api/review", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({stream: true, ...payload}), signal
    });
    if (!res.ok) throw Error((await res.json()).error || "请求失败");
    const reader = res.body.getReader(), decoder = new TextDecoder();
    let buffer = "", result = null;
    while (true) {
      const {done, value} = await reader.read();
      signal.throwIfAborted();
      buffer += decoder.decode(value, {stream: !done});
      const chunks = buffer.split(/\r?\n\r?\n/);
      buffer = done ? "" : chunks.pop();
      for (const chunk of chunks) {
        const lines = chunk.split(/\r?\n/);
        const name = lines.find(line => line.startsWith("event:"))?.slice(6).trim();
        const data = lines.filter(line => line.startsWith("data:")).map(line => line.slice(5)).join("\n");
        if (!data) continue;
        const parsed = JSON.parse(data);
        if (name === "step") {
          const follow = trace.scrollHeight - trace.scrollTop <= trace.clientHeight + 8;
          active.before(traceStep(parsed));
          if (follow) trace.scrollTop = trace.scrollHeight;
        }
        if (name === "result") result = parsed;
        if (name === "cancelled") throw new DOMException("已停止本轮分析", "AbortError");
        if (name === "error") throw Error(parsed.error || "诊断失败");
      }
      if (done) break;
    }
    if (!result) throw Error("诊断未返回结果");
    active.replaceWith(traceLine("success", "生成证据校验报告", "本轮分析完成"));
    panel.querySelector("details").open = false;
    return result;
  } catch (error) {
    if (signal.aborted || error.name === "AbortError") active.remove();
    else active.replaceWith(traceLine("failed", "联合诊断", error.message));
    throw error;
  }
}

function setBusy(value) {
  busy = value;
  for (const control of document.querySelectorAll("#form fieldset, #description, #resetCase, #openConfig, #openHistory, #boardTarget, #demoOffline, .templates button, .samples button, #standbySamples button, .fillCheck, .nextDemo")) {
    control.disabled = value;
  }
  el("analyze").disabled = busy || receiving;
  el("stopAnalysis").hidden = !activeReview;
  el("stopAnalysis").disabled = false;
  el("stopAnalysis").setAttribute("aria-label", "停止分析");
  studio.lock(value);
  el("form").setAttribute("aria-busy", String(value));
}
function dataOf(file, signal) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    const abort = () => reader.abort();
    signal.addEventListener("abort", abort, {once: true});
    reader.onloadend = () => signal.removeEventListener("abort", abort);
    reader.onabort = () => reject(signal.reason);
    reader.onload = () => resolve(reader.result.split(",")[1]);
    reader.onerror = () => reject(Error("读取附件失败"));
    reader.readAsDataURL(file);
  });
}
function rememberUploads(pending, cards, memoryOnlyShas = []) {
  const memSet = new Set(memoryOnlyShas || []);
  for (const [name, entry] of pending) {
    // Keep memory-only software attachments unsent so subsequent rounds in this tab resend them.
    if (memSet.has(entry.sha)) { entry.memoryOnly = true; continue; }
    // ZIP and some .eprj3 uploads are stored as individual members.
    const members = cards.filter(card => card.sha256 && card.name.startsWith(name + "/"));
    if (members.some(card => memSet.has(card.sha256))) {
      entry.memoryOnly = true;
      entry.retainedMembers = {hashes: members.filter(c => !memSet.has(c.sha256)).map(c => c.sha256)};
      continue;
    }
    delete entry.retainedMembers;
    entry.memoryOnly = false;
    const hashes = [entry.sha, ...members.map(card => card.sha256)];
    sent.set(entry.sha, {name, hashes});
  }
}
function rememberSession(id) {
  sessionId = id;
  try {
    if (id) sessionStorage.setItem("board-agent-session", id);
    else sessionStorage.removeItem("board-agent-session");
  } catch { /* The current tab still works when browser storage is unavailable. */ }
}

el("stopAnalysis").onclick = () => {
  if (!activeReview) return;
  const {requestId, controller} = activeReview;
  el("stopAnalysis").disabled = true;
  el("stopAnalysis").setAttribute("aria-label", "正在停止…");
  activeReview.cancel = post("/api/review/cancel", {session_id: sessionId, request_id: requestId},
    AbortSignal.timeout(3000)).catch(() => null);
  controller.abort();
};

el("form").onsubmit = e => { e.preventDefault(); return analyzeRound(false); };
el("openInspection").onclick = () => analyzeRound(true);

async function analyzeRound(manualPreview) {
  if (busy || receiving) return;
  const text = description.value.trim();
  const boardUpdate = rounds > 0 && repairs.changed();
  if (!text && !files.size && !excluded.size && !measurements.length && !excludedMeasurementIds.size && !boardUpdate) {
    status("请先描述故障、添加读数或附件。", true);
    return;
  }
  const invalidField = el("filesList").querySelector(":invalid");
  if (invalidField) {
    studio.panel(true, "files");
    for (let parent = invalidField.parentElement; parent; parent = parent.parentElement) {
      if (parent.tagName === "DETAILS") parent.open = true;
    }
    invalidField.reportValidity();
    return;
  }
  if (!repairs.ready()) return;
  const entries = [...files];
  const pending = entries.filter(([, entry]) => !sent.has(entry.sha));
  if (pending.length > 160 || pending.reduce((sum, [, entry]) => sum + entry.bytes, 0) > 48 * 1024 * 1024) {
    status("每轮新增附件最多 160 个，合计不超过 48 MiB。", true);
    return;
  }
  const regions = {}, pdfPages = {};
  for (const [name, entry] of entries) {
    if (entry.box) regions[name] = entry.box;
    if (entry.pages) pdfPages[name] = entry.pages;
    setIncluded(entry, true);
  }
  const controller = new AbortController(), requestId = crypto.randomUUID();
  let fix = null;
  const payload = {
    description: text || (boardUpdate ? "按本轮实物板状态重新核对" : rounds ? "更新本轮证据" : measurements.length ? "本轮提供实测读数" : "本轮仅添加附件"),
    request_id: requestId, source: sessionSource, csv_specs: csvSpecs, ...repairs.request(),
    // The server merges retained IDs. Resending those records would duplicate them.
    measurements: measurements.filter(m => !m.id), excluded_measurement_ids: [...excludedMeasurementIds],
    files: [], excluded_shas: [...excluded], restored_shas: [...restored], regions, pdf_pages: pdfPages,
    target_board: el("boardTarget").value, sample: demo,
    eda_meta: Object.fromEntries(edaMeta), session_id: sessionId,
    memory_only_software: Boolean(el("memoryOnlySoftware")?.checked),
    mode: effectiveMode(),
    provider_config: demo && el("demoOffline").checked ? {} : providerConfig()
  };
  // A negative discovery result must never race a newly configured backend into a send.
  if (payload.mode === "auto" && onlineAvailable === false) payload.mode = "offline";
  const preview = manualPreview || payload.mode !== "offline";
  setBusy(true);
  const firstRound = !rounds;
  status("正在核对证据…");
  try {
    for (const [name, entry] of pending) {
      controller.signal.throwIfAborted();
      payload.files.push({name, data: await dataOf(entry.file, controller.signal)});
    }
    if (preview) {
      const decision = await inspectionDesk.inspect(payload, controller.signal);
      if (!decision || decision.fix) {
        fix = decision;
        status("");
        return;
      }
      Object.assign(payload, decision);
      if (payload.local_only) payload.provider_config = {};
    }
    activeReview = {controller, requestId};
    setBusy(true);
    studio.pending(payload.description);
    const result = await streamReview(payload, controller.signal);
    controller.signal.throwIfAborted();
    rememberUploads(pending, result.evidence || [], result.memory_only_shas || []);
    restored.clear();
    rememberSession(result.session_id || sessionId);
    applyState(result);
    for (const [name, entry] of files) {
      if (result.historical_shas?.includes(entry.sha)) removeFile(name);
    }
    await repairs.restore(result);
    renderFiles();
    if (payload.mode === "claude_cli") {
      const trace = result.report?.model_trace;
      setCliModel(["agent_loop", "scoped_model"].includes(result.engine) && trace?.provider === "claude_cli" ? trace.model : "");
    }
    show(result, text);
    description.value = "";
    countCharacters();
    status("");
    await studio.completed(firstRound);
  } catch (error) {
    if (controller.signal.aborted || error.name === "AbortError") {
      status("已停止本轮分析");
      if (!el("trace").childElementCount) el("tracePanel").hidden = true;
      if (activeReview?.cancel && !(await activeReview.cancel)?.ok) {
        status("已停止本轮分析，未能确认服务端取消。", true);
      }
    } else status(error.message, true);
  } finally {
    const started = !!activeReview;
    activeReview = null;
    setBusy(false);
    if (started) studio.finish();
    if (fix) inspectionDesk.openSource(fix.fix, fix.rows);
  }
}

const examples = {
  A: ["供电使能", "输入正常，输出近零", "VIN / EN", 2],
  B: ["UART 乱码", "固定发送 0x55", "TX / RX", 3],
  C: ["输出纹波", "同一测点的两次采集", "Δ Vpp", 2],
  D: ["I²C 无应答", "外接传感器持续 NACK", "SCL / SDA", 3],
  E: ["串口速率异常", "两端配置一致仍乱码", "SYSCLK", 2],
  F1: ["周期重启 ①", "每秒重启，联查供电", "3V3 / NRST", 1],
  F2: ["周期重启 ②", "看门狗与采样漏检", "IWDG", 3],
  G: ["RS485 丢帧", "末字节丢失与 CRC 报错", "TX / DE", 2],
  H: ["跳转后 HardFault", "Bootloader 启动异常", "VTOR / PC", 1],
  I: ["异常定位到源码", "用编译映像核对崩溃现场", "PC / ELF", 2],
};
function sampleButtons(container, prefix) {
  if (!container) return;
  container.replaceChildren();
  for (const [id, [title, symptom, signal, count]] of Object.entries(examples)) {
    const label = "案例 " + id + " · " + title;
    const trigger = button(undefined, () => studio.sample(id));
    const code = node("span", id, "sampleCode");
    const text = node("span", undefined, "sampleCopy");
    text.append(node("strong", title), node("small", symptom));
    trigger.append(code, text, node("small", count + " 轮", "sampleRounds"));
    trigger.id = prefix + id;
    trigger.setAttribute("aria-label", label + "（模拟数据，" + count + " 轮）");
    trigger.disabled = busy;
    container.append(trigger);
  }
}
function renderDemo() {
  el("sourceBadge").hidden = sessionSource !== "synthetic";
  el("demoName").textContent = demo ? "模拟案例 " + demo.id + " · " + demo.title : "模拟数据";
  el("demoProgress").textContent = demo ? demo.stage + " / " + demo.steps.length + " 步" : "";
  el("demoOffline").parentElement.hidden = !demo;
  const steps = el("demoSteps");
  steps.replaceChildren();
  for (const [idx, step] of (demo?.steps || []).entries()) {
    const part = node("span", (idx + 1) + "  " + step, idx + 1 === demo.stage ? "current" : idx < demo.stage ? "done" : "");
    if (idx + 1 === demo.stage) part.setAttribute("aria-current", "step");
    steps.append(part);
  }
}
function boardOptions(state) {
  const options = state.board_options || [];
  const board = state.target_board || "";
  const select = el("boardTarget");
  select.replaceChildren(new Option("全部板号 · 分板核对", ""));
  for (const item of options) select.append(new Option(item.label, item.value));
  if (board && !options.some(o => o.value === board)) select.append(new Option(board, board));
  select.value = board;
  el("boardField").hidden = options.length <= 1 && !board;
}
el("boardTarget").onchange = () => { studio.chips(); status("已更改诊断范围。重新分析后更新工程定位与候选原因。"); };
function standby() {
  el("history").replaceChildren();
  studio.setScreen("landing");
}
function applyState(state) {
  sessionSource = state.source || sessionSource;
  demo = state.sample || null;
  renderDemo();
  boardOptions(state);
  if (typeof state.memory_only_software === "boolean") el("memoryOnlySoftware").checked = state.memory_only_software;
  if (Array.isArray(state.measurements)) {
    measurements = state.measurements.filter(m => m.active !== false);
    excludedMeasurementIds.clear();
  }
  renderMeasurements();
  if (state.csv_specs) csvSpecs = Object.assign(Object.create(null), state.csv_specs);
}
function clearWorkspaceState() {
  detachClient();
  pairVersion++;
  receiving = false;
  el("analyze").disabled = false;
  stopClock();
  pairCode = "";
  directClient = false;
  el("pairCode").textContent = "";
  el("countdown").textContent = "";
  el("copyCode").textContent = "复制连接码";
  countdown = expiresAt = null;
  connection("未连接");
  pairStatus.textContent = "";
  for (const name of files.keys()) removeFile(name);
  sent.clear();
  excluded.clear();
  restored.clear();
  studio.saved();
  demo = null;
  boardOptions({});
  edaMeta.clear();
  measurements = [];
  excludedMeasurementIds.clear();
  csvSpecs = Object.create(null);
  sessionSource = "measured";
  el("sourceBadge").hidden = true;
  dropZone.classList.remove("dragging");
  rounds = 0;
  lastMarkdown = lastJson = "";
  rememberSession("");
  fieldDesk.reset();
  guidance.reset();
  repairs.reset();
  el("form").reset();
  resetReading();
  renderMeasurements();
  el("measurementEditor").open = false;
  description.placeholder = originalPlaceholder;
  countCharacters();
  renderFiles();
  showIdentity();
  el("tracePanel").hidden = true;
  el("trace").replaceChildren();
  el("historyStatus").textContent = "";
  standby();
  el("saveHistory").hidden = el("saveMd").hidden = el("saveJson").hidden = true;
  el("roundLabel").textContent = "第 01 轮";
  el("analyze").setAttribute("aria-label", "分析故障");
  studio.chips();
  status("");
}


async function getJson(path, signal) {
  const res = await fetch(path, {cache: "no-store", signal});
  if (!res.ok) throw Error((await res.json()).error || "读取失败");
  return res.json();
}
async function loadSample(id, stage = 1) {
  if (busy) return;
  const followup = stage > 1;
  if (followup && (demo?.id !== id || stage !== demo.stage + 1)) return;
  if (!followup && studio.dirty() &&
      !window.confirm("载入案例会替换当前未提交的材料，是否继续？")) return;
  setBusy(true);
  status("正在载入模拟数据…");
  try {
    const sample = await getJson("/api/sample/" + id + "/" + stage);
    if (!followup) {
      clearWorkspaceState();
      studio.clearProject();
      applyState(sample);
    } else {
      demo = sample.sample;
      renderDemo();
      measurements.push(...sample.measurements);
      renderMeasurements();
      for (const [name, spec] of Object.entries(sample.csv_specs)) {
        csvSpecs[files.get(name)?.sha || name] = spec;
      }
    }
    description.value = [description.value.trim(), sample.description].filter(Boolean).join("\n");
    countCharacters();
    for (const file of sample.files) {
      const bytes = Uint8Array.from(atob(file.data), c => c.charCodeAt(0));
      await addFile(new File([bytes], file.name), file.name, null, pairVersion);
    }
    renderFiles();
    showIdentity();
    if (!followup) {
      const preview = node("div", undefined, "readySample");
      const mark = node("span", undefined, "sampleMark");
      mark.append(studio.icon("flask"));
      preview.append(mark, node("small", "模拟案例 " + id + "  /  第 1 轮"),
        node("h2", demo.title), node("p", sample.description.split("\n").slice(1).join("\n")),
        node("small", "已载入 " + sample.files.length + " 份证据 · " + demo.steps[0]));
      el("history").replaceChildren(preview);
    } else {
      el("history").querySelector(".nextDemo")?.remove();
    }
    status("");
    studio.finish();
    if (followup) studio.setScreen("conversation");
  } catch (error) {
    status("载入模拟数据失败 · " + error.message, true);
  } finally {
    setBusy(false);
  }
}

/* Provider configuration & optional local persistence for external APIs. */
const CONFIG_STORAGE_KEY = "board-agent-api-config";
const API_PRESETS = {
  deepseek: {base: "https://api.deepseek.com/v1", model: "deepseek-chat"},
  dashscope: {base: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-vl-max"},
  siliconflow: {base: "https://api.siliconflow.cn/v1", model: "Qwen/Qwen2.5-VL-72B-Instruct"},
  zhipu: {base: "https://open.bigmodel.cn/api/paas/v4", model: "glm-4v-plus"},
  openai: {base: "https://api.openai.com/v1", model: "gpt-4o"},
  openrouter: {base: "https://openrouter.ai/api/v1", model: "google/gemini-2.5-flash"},
  ollama: {base: "http://127.0.0.1:11434/v1", model: "qwen2.5vl:7b"}
};

function loadSavedConfig() {
  try {
    const raw = localStorage.getItem(CONFIG_STORAGE_KEY);
    if (!raw) return false;
    const saved = JSON.parse(raw);
    if (saved.mode && [...el("mode").options].some(o => o.value === saved.mode)) {
      el("mode").value = saved.mode;
    }
    if (typeof saved.apiBase === "string") el("apiBase").value = saved.apiBase;
    if (typeof saved.apiKey === "string") el("apiKey").value = saved.apiKey;
    if (typeof saved.apiModel === "string") el("apiModel").value = saved.apiModel;
    if (typeof saved.geminiKey === "string") el("geminiKey").value = saved.geminiKey;
    if (typeof saved.geminiModel === "string" && saved.geminiModel) el("geminiModel").value = saved.geminiModel;
    el("rememberConfig").checked = true;
    el("clearConfig").hidden = false;
    return true;
  } catch {
    return false;
  }
}

function persistConfigIfChecked() {
  try {
    if (el("rememberConfig").checked) {
      const mode = el("mode").value;
      localStorage.setItem(CONFIG_STORAGE_KEY, JSON.stringify(mode === "claude_cli" ? {mode} : {
        mode: el("mode").value,
        apiBase: el("apiBase").value.trim(),
        apiKey: el("apiKey").value,
        apiModel: el("apiModel").value.trim(),
        geminiKey: el("geminiKey").value,
        geminiModel: el("geminiModel").value.trim()
      }));
      el("clearConfig").hidden = false;
    } else {
      localStorage.removeItem(CONFIG_STORAGE_KEY);
      el("clearConfig").hidden = true;
    }
  } catch { /* Storage disabled. */ }
}

function setCliModel(model) {
  verifiedCliModel = model && model !== "unknown" ? model : "";
  if (el("mode").value === "claude_cli") {
    el("modeLabel").textContent = verifiedCliModel || el("mode").selectedOptions[0].textContent;
    updateApiDot();
  }
}

function effectiveMode() {
  return demo && el("demoOffline").checked ? "offline" : el("mode").value;
}
function updateApiDot() {
  const dot = el("apiDot");
  if (!dot) return;
  const mode = effectiveMode();
  let state = "offline";
  if (mode === "openai_compat") {
    state = el("apiBase").value.trim() ? "online" : "auto";
  } else if (mode === "gemini") {
    state = el("geminiKey").value.trim() ? "online" : "auto";
  } else if (mode === "claude_cli") {
    state = verifiedCliModel ? "online" : "auto";
  } else if (mode === "dsh") {
    state = "online";
  } else if (mode === "auto") {
    state = onlineAvailable === false ? "offline" : "auto";
  }
  dot.className = "apiDot " + state;
}

function syncPresetHighlights() {
  const currentBase = el("apiBase").value.trim().replace(/\/+$/, "");
  for (const btn of document.querySelectorAll("#apiPresets [data-preset]")) {
    const preset = API_PRESETS[btn.dataset.preset];
    btn.classList.toggle("active", !!preset && currentBase === preset.base);
  }
}

function syncOfflineWarning() {
  const visual = [...files.keys()].some(name => /\.(png|jpe?g|webp|pdf)$/i.test(name));
  const mode = effectiveMode();
  const offline = mode === "offline" || (mode === "auto" && onlineAvailable === false);
  const warning = el("offlineWarning");
  warning.textContent = mode === "claude_cli"
    ? "本机 CLI 只处理文本。含图片或 PDF 时会保留本机分析，不会将图像发送到模型。"
    : "当前将运行离线确定性模式，不对板照或 PDF 图像做视觉识别。";
  warning.hidden = !(visual && (offline || mode === "claude_cli"));
}
function providerConfig() {
  const mode = el("mode").value;
  if (mode === "openai_compat") {
    return {base: el("apiBase").value.trim(), key: el("apiKey").value, model: el("apiModel").value.trim()};
  }
  if (mode === "gemini") return {key: el("geminiKey").value, model: el("geminiModel").value.trim()};
  return {};
}
function syncModeFields() {
  syncOfflineWarning();
  updateApiDot();
  syncPresetHighlights();
  const mode = el("mode");
  el("openaiFields").hidden = mode.value !== "openai_compat";
  el("geminiFields").hidden = mode.value !== "gemini";
  el("autoHint").hidden = mode.value !== "auto";
  const cli = mode.value === "claude_cli";
  el("cliHint").hidden = !cli;
  el("configHint").hidden = cli;
  el("rememberText").textContent = cli ? "仅记住使用本机 CLI，不保存任何密钥" : "记住外接 API 配置到本机浏览器（刷新不丢失）";
  el("rememberRow").hidden = mode.value === "offline" || mode.value === "dsh";
  el("modeLabel").textContent = (cli && verifiedCliModel) || providerConfig().model || mode.selectedOptions[0].textContent;
  el("openConfig").title = "外接 API 与模型后端 · " + mode.selectedOptions[0].textContent;
  el("configStatus").textContent = "";
}
el("configForm").oninput = syncModeFields;
el("configForm").onsubmit = () => { persistConfigIfChecked(); };
el("closeConfig").onclick = () => el("configDialog").close();
el("rememberConfig").onchange = persistConfigIfChecked;
el("clearConfig").onclick = () => {
  try { localStorage.removeItem(CONFIG_STORAGE_KEY); } catch { /* ignore */ }
  el("rememberConfig").checked = false;
  el("clearConfig").hidden = true;
  el("apiBase").value = el("apiKey").value = el("apiModel").value = el("geminiKey").value = "";
  el("geminiModel").value = "gemini-2.5-flash";
  el("mode").value = "auto";
  syncModeFields();
  el("configStatus").textContent = "已清除本地保存的外接 API 配置。";
  el("configStatus").className = "";
};
for (const btn of document.querySelectorAll("#apiPresets [data-preset]")) {
  btn.onclick = () => {
    const preset = API_PRESETS[btn.dataset.preset];
    if (!preset) return;
    const prevBase = el("apiBase").value.trim().replace(/\/+$/, "");
    const nextBase = preset.base.replace(/\/+$/, "");
    const switchedProvider = !!prevBase && prevBase !== nextBase;
    const hadKey = !!el("apiKey").value.trim();
    el("mode").value = "openai_compat";
    el("apiBase").value = preset.base;
    el("apiModel").value = preset.model;
    if (switchedProvider && hadKey) {
      el("apiKey").value = "";
      persistConfigIfChecked();
    }
    syncModeFields();
    if (switchedProvider && hadKey) {
      el("configStatus").textContent = "已切换至 " + btn.textContent.trim() + "，原 API Key 已自动清空以防误发，请填写该厂商密钥。";
      el("configStatus").className = "";
    }
    (preset.base.includes("127.0.0.1") ? el("apiModel") : el("apiKey")).focus();
  };
}
for (const btn of document.querySelectorAll(".toggleSecret")) {
  btn.onclick = () => {
    const target = el(btn.dataset.target);
    if (!target) return;
    const show = target.type === "password";
    target.type = show ? "text" : "password";
    btn.textContent = show ? "隐藏" : "显示";
  };
}
el("mode").onchange = () => {
  syncModeFields();
  // A refresh must not silently opt an offline user back into model calls.
  try {
    if (el("mode").value === "offline") sessionStorage.setItem("board-agent-offline", "1");
    else sessionStorage.removeItem("board-agent-offline");
  } catch { /* Storage disabled. */ }
};
el("openConfig").onclick = () => el("configDialog").showModal();
el("testConfig").onclick = async () => {
  const output = el("configStatus");
  const mode = el("mode").value;
  output.textContent = "正在测试…";
  el("testConfig").disabled = true;
  try {
    const result = await post("/api/config/test", {mode, config: providerConfig()});
    if (!output.textContent || mode !== el("mode").value) return;
    if (mode === "claude_cli") setCliModel(result.ok ? result.model : "");
    output.textContent = (result.ok ? "连通正常 · " : "不可用 · ") + (result.detail || "")
      + (result.model ? " · " + result.model : "");
    output.className = result.ok ? "" : "error";
  } catch (error) {
    if (!output.textContent || mode !== el("mode").value) return;
    if (mode === "claude_cli") setCliModel("");
    output.textContent = error.message;
    output.className = "error";
  } finally {
    el("testConfig").disabled = false;
  }
};

/* Restore only metadata, never fabricate local File objects or re-upload them. */
async function restoreSession(id, switching = false) {
  if (!id) return;
  setBusy(true);
  status("正在恢复会话…");
  try {
    const state = await getJson("/api/session/" + encodeURIComponent(id));
    if (switching) clearWorkspaceState();
    fieldDesk.reset(state);
    applyState(state);
    await repairs.restore(state);
    const history = state.rounds || [];
    const latest = history.filter(round => round.report).at(-1);
    const current = Array.isArray(latest?.evidence)
      ? new Set(latest.evidence.map(card => card.sha256).filter(Boolean)) : null;
    for (const round of history) {
      for (const a of round.attachments || []) {
        const sha = a.sha256;
        if (!sha || sent.has(sha)) continue;
        sent.set(sha, {name: a.name, hashes: [sha]});
        if (current && !current.has(sha)) { excluded.add(sha); continue; }
        const card = latest?.evidence?.find(e => e.sha256 === sha);
        const detail = card?.detail || a.detail;
        const csvInfo = {channels: (detail?.channels || []).map(c => c.name || c),
          missing: !!detail?.missing_units?.length || !!latest?.warnings?.some(w => card?.id && w.startsWith(card.id + " ") && w.includes("缺少单位"))};
        const retained = card?.kind === "csv" ? {session_id:state.id, round:latest.round, sha256:sha} : null;
        files.set(a.name, {sha, bytes:a.bytes, csvInfo, retained});
        if (state.eda_meta?.[a.name]) edaMeta.set(a.name, state.eda_meta[a.name]);
      }
    }
    renderFiles();
    showIdentity();
    for (const round of history) {
      if (!round.report) continue;
      show({
        ...round, session_id: state.id, source: sessionSource,
        measurements, csv_specs: round.csv_specs || csvSpecs,
        engine: round.engine || round.report.model_trace?.mode || "offline",
        consistency: round.consistency || (round === latest ? state.consistency : null),
        evidence: round.evidence?.length ? round.evidence
          : (round.attachments || []).map(a => ({id: a.name, name: a.name, sha256: a.sha256}))
      }, round.description);
    }
    rememberSession(state.id || id);
    studio.saved();
    if (state.checklist_warning) status(state.checklist_warning, true);
    else if (latest?.memory_only_shas?.length) {
      status("已恢复历史报告。仅内存分析的固件与日志未保存，继续分析前请重新选择需要的文件。");
    } else status(latest ? "" : "该会话暂无诊断报告。");
  } catch (error) {
    if (!switching) clearWorkspaceState();
    status("未能完整恢复会话 · " + error.message, true);
  } finally {
    setBusy(false);
    studio.finish();
  }
}

loadSavedConfig();
try {
  sessionId = sessionStorage.getItem("board-agent-session") || "";
  if (sessionStorage.getItem("board-agent-offline")) el("mode").value = "offline";
} catch { /* Storage disabled. */ }
syncModeFields();
syncReadingFields();
syncReadingKind();
sampleButtons(el("standbySamples"), "standbySample");
studio.start();
guidance.start();
repairs.start();
waveCompare.start();
blindDesk.start();
standby();
getJson("/api/config").then(config => {
  onlineAvailable = (config.available || []).some(mode => mode !== "offline" && mode !== "claude_cli");
  if (config.capabilities && !config.capabilities.pdf) {
    const warning = el("supportWarning");
    warning.hidden = false;
    warning.textContent = (config.capabilities.photos ? "PDF" : "图片和 PDF") +
      " 依赖未安装，工程、CSV 与固件可照常分析。需启用时运行 python -m pip install -r requirements-web.txt。";
  }
  syncOfflineWarning();
  updateApiDot();
}).catch(() => { /* Explicit offline mode still works if backend discovery fails. */ });
restoreSession(sessionId);
