"use strict";

const el = id => document.getElementById(id);
const files = new Map();       // Display name -> local file or restored metadata
const sent = new Map();        // SHA-256 -> original server name and archive members
const excluded = new Set();
const edaMeta = new Map();
const excludedMeasurementIds = new Set();
let measurements = [], linkedCheck = null, csvSpecs = Object.create(null);
let sessionSource = "measured", activeReview = null, onlineAvailable = null;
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
  damage: "【坏板 · 短路/发烫/烧毁】\n板号与故障经过：\n异常位置或发热器件：\n断电后电源轨对地阻值：\n已有电压、电流记录：",
  silent: "【隐蔽失效 · 表面完好上电不工作】\n板号与预期功能：\n上电现象：\n电源、复位与时钟读数：\n固件版本与接口配置：",
  design: "【烂板 · 纹波大/不稳定/设计体检】\n板号与输入、负载条件：\n异常频率与触发条件：\n测点、探头接法与带宽：\n预期与实测峰峰值："
};
function countCharacters() {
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
document.addEventListener("click", e => {
  const menu = el("quickMenu");
  if (menu?.open && !menu.contains(e.target)) menu.open = false;
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && el("quickMenu")?.open) el("quickMenu").open = false;
});

/* A check belongs to its original round, even after a newer report arrives. */
const units = {voltage: ["V", "mV"], resistance: ["Ω", "kΩ", "MΩ"], current: ["mA", "A"]};
const metric = el("measurementMetric"), readingKind = el("measurementKind");
function syncSwRetestCaptures() {
  const sel = el("swRetestCapture");
  if (!sel) return;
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
  el("uartFields").hidden = metric.value !== "uart_rx";
  el("swRetestFields").hidden = metric.value !== "sw_retest";
  el("noteField").hidden = metric.value !== "other";
  if (metric.value === "sw_retest") {
    readingKind.value = "retest";
    syncSwRetestCaptures();
  }
  el("measurementError").textContent = "";
}
function syncReadingKind() {
  el("receiverField").hidden = readingKind.value !== "retest";
  if (el("receiverField").hidden) el("onlyReceiverChanged").checked = false;
}
metric.onchange = syncReadingFields;
readingKind.onchange = syncReadingKind;
function unlinkCheck() {
  linkedCheck = null;
  el("checkOrigin").textContent = "";
  el("checkLink").hidden = true;
}
el("unlinkCheck").onclick = unlinkCheck;
function resetReading() {
  unlinkCheck();
  for (const input of el("measurementEditor").querySelectorAll("input")) {
    if (input.type === "checkbox") input.checked = false;
    else input.value = "";
  }
  el("continuityValue").value = "";
  readingKind.value = "measured";
  metric.value = "voltage";
  syncReadingFields();
  syncReadingKind();
}
function readingInput() {
  return el(({
    continuity: "continuityValue",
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
function fillCheck(check, round, input) {
  if (busy) return;
  resetReading();
  linkedCheck = {id: check.id, round, input};
  el("checkLink").hidden = false;
  el("checkOrigin").textContent = "正在回填第 " + round + " 轮检查项 · " + check.id;
  el("measurementPoint").value = checkPoint(check);
  const text = check.instruction;
  metric.value = /通断|导通/.test(text) ? "continuity" : /阻值|电阻/.test(text) ? "resistance"
    : /电流/.test(text) ? "current" : /串口|接收端|UART/i.test(text) ? "uart_rx" : "voltage";
  syncReadingFields();
  el("measurementEditor").open = true;
  el("measurementEditor").scrollIntoView({block: "center"});
  readingInput().focus();
}
function renderMeasurements() {
  const list = el("measurementList");
  list.replaceChildren();
  el("measurementCount").textContent = measurements.length;
  for (const [index, m] of measurements.entries()) {
    const item = node("li", undefined, "row");
    const value = m.metric === "other" ? m.value || m.note
      : m.metric === "uart_rx"
        ? [m.rx_hex, m.receiver_baud && m.receiver_baud + " baud", m.only_receiver_changed && "仅改接收端"].filter(Boolean).join(" · ")
        : m.metric === "sw_retest"
          ? [m.change_summary || m.value, m.passed ? "复测通过" : "未通过", m.only_target_changed && "单变量"].filter(Boolean).join(" · ")
          : [m.value, m.unit].join(" ").trim();
    const label = node("div");
    label.append(node("strong", [m.point, value].filter(Boolean).join(" · ")),
      node("small", [m.id, m.kind === "retest" ? "返修后复测" : "实测读数", m.condition,
        m.check_id && "第 " + m.check_round + " 轮 " + m.check_id].filter(Boolean).join(" · ")));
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
  } else if (m.metric === "continuity") {
    m.value = value;
    m.unit = "";
  } else if (m.metric === "uart_rx") {
    if (!/^(?:[0-9a-f]{2}\s*){1,32}$/i.test(value)) return invalid(input, "填写 1 至 32 个十六进制字节，例如 55 55 55 55。");
    m.rx_hex = value.match(/[0-9a-f]{2}/gi).join(" ").toUpperCase();
    const baud = el("receiverBaud");
    if (!baud.validity.valid || (baud.value && !Number.isSafeInteger(baud.valueAsNumber))) {
      return invalid(baud, "接收波特率应为 1 至 4000000 的整数。");
    }
    if (baud.value) m.receiver_baud = baud.valueAsNumber;
    m.only_receiver_changed = m.kind === "retest" && el("onlyReceiverChanged").checked;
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
    linkedCheck.input.checked = true;
    linkedCheck.input.onchange();
  }
  measurements.push(m);
  renderMeasurements();
  resetReading();
  el("measurementEditor").open = false;
  status("已添加读数，点击分析后纳入本轮证据。");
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
  return key === "logic" || (!standalone && /^(tx|rx|d[0-7])$/.test(key)) ? "logic" : "";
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
  const info = {channels, missing: !time || !unit || !secUnit};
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
      finishColumn();
      ctx.lineTo(x, y(v));
      column = x;
      low = high = v;
    }
    low = Math.min(low, v);
    high = Math.max(high, v);
    last = v;
  }
  finishColumn();
  ctx.stroke();
  return info;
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
  function controls(info) {
    const channels = info?.channels || [];
    if (channels.length > 1 || (channels.length && spec.channel)) {
      field("通道", "channel", channels).parentElement.className = "wide";
    } else if (!channels.length) {
      field("通道", "channel").parentElement.className = "wide";
    }
    if (channels.length > 1) {
      const secChoices = channels.filter(c => c !== (spec.channel || channels[0]));
      field("第二通道（I²C）", "secondary_channel", secChoices.length ? secChoices : channels).parentElement.className = "wide";
    } else if (!channels.length && spec.secondary_channel) {
      field("第二通道（I²C）", "secondary_channel").parentElement.className = "wide";
    }
    field("时间单位", "time_unit", ["s", "ms", "us", "ns"]);
    field("数值单位", "unit", ["V", "mV", "logic"]);
    if (channels.length > 1 || spec.secondary_channel || spec.secondary_unit) {
      field("第二通道单位", "secondary_unit", ["V", "mV", "logic"]);
    }
    field("分析模式", "task", ["dc", "ripple", "uart", "i2c", "spi", "pwm", "reset", "can", "rs485", "usb"]);
    field("测点名", "point");
    if (entry.settingsOpen === undefined && (info?.missing || channels.length > 1)) details.open = true;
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
      wrap.append(canvas, hint);
      details.before(wrap);
      entry.preview = {wrap, selection, ready: drawWave(canvas, entry.file, hint, {...spec}).catch(() => {
        hint.textContent = "无法预览，请检查 CSV 格式。";
        canvas.hidden = true;
      })};
    }
    const cached = entry.preview;
    details.before(cached.wrap);
    cached.ready.then(info => {
      if (details.isConnected && entry.preview === cached && !grid.childElementCount) controls(info);
    });
  }
  if (entry.file) preview();
  else controls(entry.csvInfo);
}

/* Attachment lifecycle */
function kind(name) {
  if (design.test(name)) return "EDA 工程";
  if (/\.zip$/i.test(name)) return "ZIP";
  if (/\.csv$/i.test(name)) return "波形 CSV";
  if (/\.(png|jpe?g|webp)$/i.test(name)) return "板照";
  if (/\.(ioc|c|h|cpp|hpp|ino|ld|dts|dtsi|conf|ini)$/i.test(name)) return "固件";
  if (/\.(log|jsonl|crash|dump|map)$/i.test(name) || /\.snapshot\.json$/i.test(name)) return "运行态";
  if (/\.pdf$/i.test(name)) return "PDF";
  return "文本";
}

function setIncluded(entry, include) {
  const stored = sent.get(entry.sha);
  if (!stored) return;
  for (const sha of stored.hashes) {
    if (include) excluded.delete(sha);
    else excluded.add(sha);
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
    li.append(head, node("small", [size, entry.file ? (sent.has(entry.sha) ? "已上传" : "待上传")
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
  entry.file ||= file;
  setIncluded(entry, true);
  files.set(key, entry);
  if (identity) edaMeta.set(key, identity);
}

async function addFiles(selected, folder = false) {
  if (busy || !selected.length) return;
  const names = el("files").accept.split(",");
  const valid = selected.filter(file => folder ? design.test(file.name)
    : names.some(ext => file.name.toLowerCase().endsWith(ext)));
  if (!valid.length) { status(folder ? "文件夹中未找到支持的 EDA 文件。" : "没有可用的附件，请检查文件类型。", true); return; }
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
  }
}

for (const id of ["files", "folder"]) {
  el(id).onchange = e => {
    const selected = Array.from(e.target.files);
    e.target.value = "";
    addFiles(selected, id === "folder");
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

/* Pairing. A completed batch stops /receive, but locate still needs the code. */
const pairStatus = el("pairStatus");
let countdown, expiresAt;
function connection(text, state = "") {
  el("connection").textContent = "EDA " + text;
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
el("pair").onclick = async () => {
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
      receiving = true;
      el("analyze").disabled = true;
      const result = await post("/api/eda/receive", {code: pairCode});
      if (version !== pairVersion) return;
      if (!result.pending) {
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
      if (result.batch_done && (result.pending || !result.remaining)) {
        stopClock();
        connection("已接收", "online");
        if (result.project) showIdentity([result.project]);
        pairStatus.textContent = "本批图页已全部接收，可开始分析。";
        return;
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

async function locateInEda(hypothesis, feedback) {
  if (!pairCode) {
    feedback.textContent = "请先点击「从 EDA 导入」完成配对。";
    return;
  }
  const loc = hypothesis.location || {};
  try {
    await post("/api/eda/locate", {
      code: pairCode, session_id: sessionId,
      documentUuid: loc.document_uuid || "", documentType: loc.document_type || null,
      ref: loc.ref || "", net: loc.net || "", pin: loc.pin || "", objectIds: loc.object_ids || [],
      summary: hypothesis.category + " · " + (loc.label || "") + " · " + hypothesis.status
    });
    feedback.textContent = "已下发定位指令，请在嘉立创 EDA 中查看高亮。";
  } catch (error) {
    feedback.textContent = error.message;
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
  let total = 0;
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
      total += items.length;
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
  panel.prepend(node("summary", "工程一致性与隐患体检 · " + boards.length + " 块板 · 检出 " + total + " 项"));
  panel.append(node("small", "仅统计本次返回的检查项。未见异常仍需结合完整图页和实测确认。"));
  panel.open = total > 0;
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
function checklist(items, references, round) {
  const section = node("section", undefined, "checks");
  const title = node("h3"), list = node("ol");
  const progressBar = node("div", undefined, "checkProgress");
  const progressFill = node("div", undefined, "checkProgressFill");
  progressBar.append(progressFill);
  function progress() {
    const done = list.querySelectorAll(":checked").length;
    title.textContent = "下一步检查 · 已完成 " + done + " / " + items.length;
    progressFill.style.width = (items.length ? Math.round(done / items.length * 100) : 0) + "%";
  }
  for (const check of items) {
    const li = node("li");
    const label = node("label");
    const input = node("input");
    input.type = "checkbox";
    input.checked = measurements.some(m => m.check_id === check.id && m.check_round === round);
    input.onchange = progress;
    label.append(input, node("span", "操作"), node("strong", check.instruction));
    const row = node("div", undefined, "row");
    const fill = button("回填实测", () => fillCheck(check, round, input), "fillCheck");
    fill.id = "fillCheck-" + round + "-" + check.id;
    row.append(label, fill);
    li.append(row, branchCards(check.expected_if_true, check.expected_if_false),
      references(check.evidence));
    list.append(li);
  }
  progress();
  section.append(title, progressBar, list);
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
        const pre = node("pre");
        pre.textContent = snip.lines.map(item => {
          const mark = item.line >= s.line_start && item.line <= (s.line_end || s.line_start) ? ">" : " ";
          return mark + " " + String(item.line).padStart(4, " ") + " | " + item.text;
        }).join("\n");
        swWrap.append(pre);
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
    card.append(button("在嘉立创 EDA 中定位高亮", () => locateInEda(h, feedback), "edaLocateBtn"), feedback);
  }
  return card;
}

function show(result, descriptionText) {
  const r = result.report, trace = r.model_trace || {};
  const boards = result.consistency?.per_board || [];
  const warnings = result.warnings || [], evidence = result.evidence || [];
  const {index, references} = evidenceIndex(evidence);
  const history = el("history");
  if (!rounds) history.replaceChildren();
  else history.firstElementChild.open = false;
  rounds = result.round || rounds + 1;
  const article = node("details", undefined, "round");
  article.open = true;
  const engine = result.engine || trace.mode;
  const info = [engine === "offline" ? "确定性诊断" : engine === "agent_loop" ? "Agent 联合诊断" : engine,
    trace.provider, trace.model].filter(Boolean).join(" · ");
  const heading = node("summary", "第 " + rounds + " 轮");
  heading.append(node("small", info));
  const hero = node("div", undefined, "reportHero reportHero--" + (r.conclusion_status || "hypothesis"));
  const tags = node("div", undefined, "actions");
  tags.append(badge(statusLabels[r.conclusion_status] || r.conclusion_status, "conclusion " + r.conclusion_status));
  if (trace.triage_profile) tags.append(badge(trace.triage_profile, "profile"));
  const metrics = node("div", undefined, "metrics");
  for (const [label, items, cls] of [
    ["候选原因", r.hypotheses, "metric-hypotheses"],
    ["下一步检查", r.checks, "metric-checks"],
    ["告警", warnings, "metric-warnings"],
    ["证据", evidence, "metric-evidence"]
  ]) {
    const stat = node("div", undefined, cls + (items === warnings && items.length ? " warning" : ""));
    stat.append(node("strong", String(items.length)), node("small", label));
    metrics.append(stat);
  }
  hero.append(tags, node("p", r.summary, "reportSummary"), metrics);
  article.append(heading, hero);
  if (descriptionText) {
    const record = node("details", undefined, "record");
    record.append(node("summary", "本轮故障与补测记录"), node("p", descriptionText));
    article.append(record);
  }
  for (const message of warnings) article.append(node("p", message, "warningBanner"));
  if (result.consistency) article.append(consistencyPanel(result.consistency));
  article.append(checklist(r.checks, references, rounds), node("h3", "候选原因 · " + r.hypotheses.length));
  for (const h of r.hypotheses) article.append(candidate(h, references, result.roi_images || [], result.software_snippets || {}));
  if (!r.hypotheses.length) article.append(node("small", "现有证据不足以列出候选原因，请按检查清单补测。"));
  if (r.out_of_scope_notes?.length) {
    const lab = node("section", undefined, "labCard");
    const ul = node("ul");
    for (const note of r.out_of_scope_notes) ul.append(node("li", note));
    lab.append(node("h4", "物理黑盒 · 超出当前材料可确认范围（实验室 FA 边界）"), ul);
    article.append(lab);
  }
  article.append(index);
  history.prepend(article);
  showIdentity(boards);
  lastMarkdown = result.markdown || "";
  lastJson = JSON.stringify(result, null, 2);
  el("saveMd").hidden = !lastMarkdown;
  el("saveJson").hidden = false;
  el("analyze").textContent = "根据补充证据重新分析";
  description.placeholder = "补充上轮问题的回答、新测点或返修后的读数…";
  el("roundLabel").textContent = "第 " + String(rounds + 1).padStart(2, "0") + " 轮";
}

function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], {type}));
  const a = node("a");
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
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
  const text = String(step.error || step.summary || "");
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
  for (const control of document.querySelectorAll("#form fieldset, #description, #resetCase, #openConfig, #openHistory, .templates button, .samples button, .fillCheck")) {
    control.disabled = value;
  }
  el("analyze").disabled = busy || receiving;
  el("stopAnalysis").hidden = !activeReview;
  el("stopAnalysis").disabled = false;
  el("stopAnalysis").textContent = "停止分析";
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
    if (memSet.has(entry.sha)) continue;
    // ZIP and some .eprj3 uploads are stored as individual members.
    const members = cards.filter(card => card.sha256 && card.name.startsWith(name + "/"));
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
  el("stopAnalysis").textContent = "正在停止…";
  activeReview.cancel = post("/api/review/cancel", {session_id: sessionId, request_id: requestId},
    AbortSignal.timeout(3000)).catch(() => null);
  controller.abort();
};

el("form").onsubmit = async e => {
  e.preventDefault();
  if (busy || receiving) return;
  const text = description.value.trim();
  if (!text && !files.size && !excluded.size && !measurements.length && !excludedMeasurementIds.size) {
    status("请先描述故障、添加读数或附件。", true);
    return;
  }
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
  activeReview = {controller, requestId};
  const payload = {
    description: text || (rounds ? "更新本轮证据" : measurements.length ? "本轮提供实测读数" : "本轮仅添加附件"),
    request_id: requestId, source: sessionSource, csv_specs: csvSpecs,
    // The server merges retained IDs. Resending those records would duplicate them.
    measurements: measurements.filter(m => !m.id), excluded_measurement_ids: [...excludedMeasurementIds],
    files: [], excluded_shas: [...excluded], regions, pdf_pages: pdfPages,
    eda_meta: Object.fromEntries(edaMeta), session_id: sessionId,
    memory_only_software: Boolean(el("memoryOnlySoftware")?.checked),
    mode: el("mode").value, provider_config: providerConfig()
  };
  setBusy(true);
  status("正在读取证据并运行联合诊断…");
  try {
    for (const [name, entry] of pending) {
      controller.signal.throwIfAborted();
      payload.files.push({name, data: await dataOf(entry.file, controller.signal)});
    }
    const result = await streamReview(payload, controller.signal);
    controller.signal.throwIfAborted();
    rememberUploads(pending, result.evidence || [], result.memory_only_shas || []);
    rememberSession(result.session_id || sessionId);
    applyState(result);
    renderFiles();
    show(result, text);
    description.value = "";
    countCharacters();
    status("本轮已完成。可补充读数或附件，再次分析。");
    if (window.matchMedia("(max-width: 900px)").matches) el("history").scrollIntoView({block: "start"});
  } catch (error) {
    if (controller.signal.aborted || error.name === "AbortError") {
      status("已停止本轮分析");
      if (!el("trace").childElementCount) el("tracePanel").hidden = true;
      if (activeReview.cancel && !(await activeReview.cancel)?.ok) {
        status("已停止本轮分析，未能确认服务端取消。", true);
      }
    } else status(error.message, true);
  } finally {
    activeReview = null;
    setBusy(false);
  }
};

function sampleButtons(container, prefix) {
  if (!container) return;
  for (const [id, title] of Object.entries({A: "供电使能", B: "UART 乱码", C: "输出纹波"})) {
    const label = "案例 " + id + " · " + title;
    const trigger = button(label, () => {
      if (el("quickMenu")) el("quickMenu").open = false;
      loadSample(id);
    });
    trigger.id = prefix + id;
    trigger.setAttribute("aria-label", label + "（模拟数据）");
    trigger.disabled = busy;
    container.append(trigger);
  }
}
function standby() {
  el("history").replaceChildren(el("standby").content.cloneNode(true));
  sampleButtons(el("standbySamples"), "standbySample");
}
function applyState(state) {
  sessionSource = state.source || sessionSource;
  el("sourceBadge").hidden = sessionSource !== "synthetic";
  if (Array.isArray(state.measurements)) {
    measurements = state.measurements.filter(m => m.active !== false);
    excludedMeasurementIds.clear();
  }
  renderMeasurements();
  if (state.csv_specs) csvSpecs = Object.assign(Object.create(null), state.csv_specs);
}
function clearWorkspaceState() {
  pairVersion++;
  receiving = false;
  el("analyze").disabled = false;
  stopClock();
  pairCode = "";
  el("pairCode").textContent = "";
  el("countdown").textContent = "";
  el("copyCode").textContent = "复制连接码";
  countdown = expiresAt = null;
  connection("未连接");
  pairStatus.textContent = "";
  for (const name of files.keys()) removeFile(name);
  sent.clear();
  excluded.clear();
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
  el("sessionList").replaceChildren();
  el("historyStatus").textContent = "";
  standby();
  el("saveMd").hidden = el("saveJson").hidden = true;
  el("roundLabel").textContent = "第 01 轮";
  el("analyze").textContent = "分析故障";
  status("");
}
el("resetCase").onclick = clearWorkspaceState;

async function getJson(path, signal) {
  const res = await fetch(path, {cache: "no-store", signal});
  if (!res.ok) throw Error((await res.json()).error || "读取失败");
  return res.json();
}
async function loadSample(id) {
  if (busy) return;
  setBusy(true);
  status("正在载入模拟数据…");
  let sample;
  try {
    sample = await getJson("/api/sample/" + id);
  } catch (error) {
    status("载入模拟数据失败 · " + error.message, true);
    setBusy(false);
    return;
  }
  clearWorkspaceState();
  try {
    applyState({...sample, source: "synthetic"});
    description.value = sample.description;
    countCharacters();
    for (const file of sample.files) {
      const bytes = Uint8Array.from(atob(file.data), c => c.charCodeAt(0));
      await addFile(new File([bytes], file.name), file.name, null, pairVersion);
    }
    renderFiles();
    showIdentity();
    status("已载入" + sample.title + "（模拟数据），点击「分析故障」开始。");
    el("sourceBadge").scrollIntoView({block: "nearest"});
  } catch (error) {
    clearWorkspaceState();
    status("载入模拟数据失败 · " + error.message, true);
  } finally {
    setBusy(false);
  }
}

const historyDialog = el("historyDialog");
el("closeHistory").onclick = () => historyDialog.close();
el("openHistory").onclick = async () => {
  const list = el("sessionList"), message = el("historyStatus");
  list.replaceChildren();
  message.textContent = "正在读取历史记录…";
  message.className = "";
  historyDialog.showModal();
  const controller = new AbortController();
  historyDialog.onclose = () => controller.abort();
  try {
    const {sessions} = await getJson("/api/sessions", controller.signal);
    if (controller.signal.aborted) return;
    message.textContent = sessions.length ? "切换会话将清空当前未提交的内容。" : "还没有完成的诊断。";
    for (const item of sessions) {
      const open = button("", () => {
        historyDialog.close();
        clearWorkspaceState();
        restoreSession(item.id);
      }, "sessionItem");
      open.id = "session-" + item.id;
      const head = node("span", undefined, "actions");
      head.append(node("strong", item.board || "未载入工程"), badge(item.rounds + " 轮"),
        badge(statusLabels[item.conclusion_status] || item.conclusion_status, item.conclusion_status));
      if (item.source === "synthetic") head.append(badge("模拟数据", "hypothesis"));
      const updated = item.updated || item.created;
      const date = new Date(typeof updated === "number" && updated < 1e12 ? updated * 1000 : updated);
      open.append(head, node("span", item.summary), node("small", date.toLocaleString("zh-CN")));
      list.append(open);
    }
  } catch (error) {
    if (controller.signal.aborted) return;
    message.textContent = "读取历史记录失败 · " + error.message;
    message.className = "error";
  }
};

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
      localStorage.setItem(CONFIG_STORAGE_KEY, JSON.stringify({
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

function updateApiDot() {
  const dot = el("apiDot");
  if (!dot) return;
  const mode = el("mode").value;
  let state = "offline";
  if (mode === "openai_compat") {
    state = el("apiBase").value.trim() ? "online" : "auto";
  } else if (mode === "gemini") {
    state = el("geminiKey").value.trim() ? "online" : "auto";
  } else if (mode === "dsh") {
    state = "online";
  } else if (mode === "auto") {
    state = onlineAvailable ? "online" : onlineAvailable === false ? "offline" : "auto";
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
  const mode = el("mode").value;
  const key = el("apiKey").value.trim() || el("geminiKey").value.trim();
  const offline = mode === "offline" || (mode === "auto" && onlineAvailable === false && !key);
  el("offlineWarning").hidden = !(visual && offline);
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
  el("rememberRow").hidden = mode.value === "offline" || mode.value === "dsh";
  el("modeLabel").textContent = providerConfig().model || mode.selectedOptions[0].textContent;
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
  output.textContent = "正在测试…";
  el("testConfig").disabled = true;
  try {
    const result = await post("/api/config/test", {mode: el("mode").value, config: providerConfig()});
    if (!output.textContent) return;
    output.textContent = (result.ok ? "连通正常 · " : "不可用 · ") + (result.detail || "")
      + (result.model ? " · " + result.model : "");
    output.className = result.ok ? "" : "error";
  } catch (error) {
    output.textContent = error.message;
    output.className = "error";
  } finally {
    el("testConfig").disabled = false;
  }
};

/* Restore only metadata, never fabricate local File objects or re-upload them. */
async function restoreSession(id) {
  if (!id) return;
  setBusy(true);
  status("正在恢复会话…");
  try {
    const state = await getJson("/api/session/" + encodeURIComponent(id));
    applyState(state);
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
        files.set(a.name, {sha, bytes: a.bytes, csvInfo});
        if (state.eda_meta?.[a.name]) edaMeta.set(a.name, state.eda_meta[a.name]);
      }
    }
    renderFiles();
    showIdentity();
    for (const round of history) {
      if (!round.report) continue;
      show({
        ...round, session_id: state.id, source: sessionSource,
        measurements, csv_specs: csvSpecs,
        engine: round.engine || round.report.model_trace?.mode || "offline",
        consistency: round.consistency || (round === latest ? state.consistency : null),
        evidence: round.evidence?.length ? round.evidence
          : (round.attachments || []).map(a => ({id: a.name, name: a.name, sha256: a.sha256}))
      }, round.description);
    }
    if (latest?.trace?.length) {
      el("tracePanel").hidden = false;
      el("tracePanel").querySelector("details").open = false;
      el("trace").replaceChildren(...latest.trace.map(traceStep));
    }
    rememberSession(state.id || id);
    status(latest ? "已恢复 " + rounds + " 轮历史记录，可继续补充证据。" : "该会话暂无诊断报告。");
  } catch (error) {
    clearWorkspaceState();
    status("未能完整恢复会话 · " + error.message, true);
  } finally {
    setBusy(false);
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
sampleButtons(el("quickSamples"), "quickSample");
standby();
getJson("/api/config").then(config => {
  onlineAvailable = (config.available || []).some(mode => mode !== "offline");
  syncOfflineWarning();
  updateApiDot();
}).catch(() => { /* Explicit offline mode still works if backend discovery fails. */ });
restoreSession(sessionId);
