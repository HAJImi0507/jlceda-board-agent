"use strict";
const el = id => document.getElementById(id);
const files = new Map();          // name -> {file, sha}
const regions = new Map();        // name -> {box:[x1,y1,x2,y2]} | quadrant string
const pdfPages = new Map();       // name -> "1,3"
const sent = new Set();           // sha256 already uploaded in this session
let rounds = 0, pairVersion = 0, pairCode = "", sessionId = "";
let lastMarkdown = "", lastJson = "";
let roiTarget = null;

const STATUS_LABEL = {confirmed:"已验证结论", hypothesis:"待验证假设", ruled_out:"已排除", out_of_scope:"超出范围"};
const status = (msg, bad=false) => { el("status").textContent = msg; el("status").className = bad ? "error" : ""; };
function node(tag, text, cls) {
  const n = document.createElement(tag);
  if (text !== undefined) n.textContent = text;
  if (cls) n.className = cls;
  return n;
}
async function post(path, data) {
  const res = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(data)});
  const body = await res.json();
  if (!res.ok) throw Error(body.error || "请求失败");
  return body;
}
async function sha256(file) {
  const buf = await file.arrayBuffer();
  const digest = await crypto.subtle.digest("SHA-256", buf);
  return [...new Uint8Array(digest)].map(b => b.toString(16).padStart(2, "0")).join("");
}
function dataOf(file) {
  return new Promise((resolve, reject) => {
    const r = new FileReader();
    r.onload = () => resolve(r.result.split(",")[1]);
    r.onerror = () => reject(Error("读取附件失败"));
    r.readAsDataURL(file);
  });
}

/* ---------------------------------------------------------------- files --- */
function drawWave(canvas, file) {
  const ctx = canvas.getContext("2d");
  const w = canvas.clientWidth || 320, h = 120, dpr = window.devicePixelRatio || 1;
  canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  file.text().then(text => {
    const rows = text.trim().split(/\r?\n/).filter(Boolean);
    if (rows.length < 2) return;
    const head = rows[0].split(/[,;\t]/);
    const points = [];
    for (let i = 1; i < rows.length; i++) {
      const cells = rows[i].split(/[,;\t]/);
      const t = Number(cells[0]), v = Number(cells[1]);
      if (Number.isFinite(t) && Number.isFinite(v)) points.push([t, v]);
    }
    if (points.length < 2) return;
    const xs = points.map(p => p[0]), ys = points.map(p => p[1]);
    const minx = Math.min(...xs), maxx = Math.max(...xs);
    const miny = Math.min(...ys), maxy = Math.max(...ys);
    const x = t => 8 + (t - minx) / ((maxx - minx) || 1) * (w - 16);
    const y = v => h - 10 - (v - miny) / ((maxy - miny) || 1) * (h - 20);
    ctx.strokeStyle = "#28383a"; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(0, h - 10); ctx.lineTo(w, h - 10); ctx.stroke();
    ctx.strokeStyle = "#9af3cc"; ctx.lineWidth = 1.5;
    ctx.beginPath();
    points.forEach(([t, v], i) => { if (i) ctx.lineTo(x(t), y(v)); else ctx.moveTo(x(t), y(v)); });
    ctx.stroke();
    ctx.fillStyle = "#afbfbe"; ctx.font = "11px Consolas, monospace";
    ctx.fillText(head[0] + " → " + head[1] + " · " + points.length + " 点", 8, 12);
  });
}

function renderFiles() {
  const list = el("filesList");
  list.replaceChildren();
  for (const [name, entry] of files) {
    const li = node("li");
    const head = node("div", name + " · " + Math.ceil(entry.file.size / 1024) + " KiB", "filemeta");
    li.append(head);
    if (/\.(png|jpe?g|webp)$/i.test(name)) {
      const img = document.createElement("img");
      img.className = "thumb"; img.alt = name + " 预览";
      img.src = URL.createObjectURL(entry.file);
      li.append(img);
      const box = regions.get(name);
      const btn = node("button", box ? "重新框选 ROI" : "框选 ROI");
      btn.type = "button";
      btn.onclick = () => openRoi(name, entry.file);
      li.append(btn);
      if (box) li.append(node("span", " ROI " + box.map(v => v.toFixed(2)).join(", "), "filemeta"));
    } else if (/\.csv$/i.test(name)) {
      const canvas = document.createElement("canvas");
      canvas.className = "wave"; canvas.setAttribute("role", "img");
      canvas.setAttribute("aria-label", name + " 波形预览");
      li.append(canvas);
      drawWave(canvas, entry.file);
    } else if (/\.pdf$/i.test(name)) {
      const label = node("label", "页码");
      const input = document.createElement("input");
      input.placeholder = "默认前 4 页，例如 1,3";
      input.value = pdfPages.get(name) || "";
      input.oninput = () => { if (input.value.trim()) pdfPages.set(name, input.value.trim()); else pdfPages.delete(name); };
      label.append(input); li.append(label);
    }
    const remove = node("button", "移除"); remove.type = "button";
    remove.onclick = () => { files.delete(name); regions.delete(name); pdfPages.delete(name); renderFiles(); };
    li.append(remove);
    list.append(li);
  }
}

for (const id of ["files", "folder"]) {
  el(id).onchange = async e => {
    for (const file of [...e.target.files]) {
      if (id === "folder" && !/\.(esch2|epcb2|eprj3|epro|epro2)$/i.test(file.name)) continue;
      const key = file.webkitRelativePath || file.name;
      files.set(key, {file, sha: await sha256(file)});
    }
    renderFiles(); e.target.value = "";
  };
}

/* ------------------------------------------------------------------ ROI --- */
function openRoi(name, file) {
  roiTarget = name;
  el("roiTitle").textContent = "框选 ROI · " + name;
  el("roiImage").src = URL.createObjectURL(file);
  el("roiBox").hidden = true;
  el("roiDialog").showModal();
}
(function wireRoi() {
  const img = el("roiImage"), box = el("roiBox"), stage = img.parentElement;
  let start = null;
  const norm = e => {
    const r = img.getBoundingClientRect();
    return [Math.min(1, Math.max(0, (e.clientX - r.left) / r.width)),
            Math.min(1, Math.max(0, (e.clientY - r.top) / r.height))];
  };
  stage.onmousedown = e => { start = norm(e); box.hidden = false; };
  stage.onmousemove = e => {
    if (!start) return;
    const [x, y] = norm(e);
    const r = img.getBoundingClientRect(), s = stage.getBoundingClientRect();
    const left = Math.min(start[0], x) * r.width + r.left - s.left;
    const top = Math.min(start[1], y) * r.height + r.top - s.top;
    box.style.left = left + "px"; box.style.top = top + "px";
    box.style.width = Math.abs(x - start[0]) * r.width + "px";
    box.style.height = Math.abs(y - start[1]) * r.height + "px";
    box.dataset.box = [Math.min(start[0], x), Math.min(start[1], y),
                       Math.max(start[0], x), Math.max(start[1], y)].join(",");
  };
  window.addEventListener("mouseup", () => { start = null; });
  el("roiClear").onclick = () => {
    regions.delete(roiTarget);
    box.dataset.box = "";
    el("roiDialog").close();
    renderFiles();
  };
  el("roiDialog").addEventListener("close", () => {
    const raw = box.dataset.box;
    if (roiTarget && raw) {
      const values = raw.split(",").map(Number);
      if (values[2] - values[0] > 0.01 && values[3] - values[1] > 0.01) regions.set(roiTarget, values);
    }
    box.dataset.box = "";
    renderFiles();
  });
})();

/* ------------------------------------------------------------------ EDA --- */
const edaMeta = new Map();       // name -> identity pushed by the extension

el("pair").onclick = async () => {
  const version = ++pairVersion, label = el("pairStatus");
  try {
    const start = await post("/api/eda/start", {});
    pairCode = start.code;
    label.textContent = "在 EDA 的 Board Agent 菜单选择「连接诊断台（一次配对）」并粘贴连接码（3 分钟有效）：" + pairCode;
    while (version === pairVersion) {
      await new Promise(resolve => setTimeout(resolve, 1800));
      if (version !== pairVersion) return;
      const result = await post("/api/eda/receive", {code: pairCode});
      if (result.pending) {
        if (result.expires_in !== undefined && result.expires_in <= 0) {
          label.textContent = "连接码已过期，请重新连接。";
          return;
        }
        if (result.batch_done) {
          const board = (result.project && result.project.boardName) || "当前工程";
          label.textContent = "本批图页已全部接收（" + board + "），可继续从 EDA 发送或直接分析。";
        }
        continue;
      }
      const bytes = Uint8Array.from(atob(result.data), c => c.charCodeAt(0));
      const file = new File([bytes], result.name);
      files.set(result.name, {file, sha: await sha256(file)});
      if (result.identity) edaMeta.set(result.name, result.identity);
      renderFiles();
      await post("/api/eda/ack", {code: pairCode, ids: [result.id]});
      label.textContent = "已收到 " + result.name + (result.remaining ? "，还有 " + result.remaining + " 个图页待接收" : "");
    }
  } catch (error) { if (version === pairVersion) label.textContent = error.message; }
};

async function locateInEda(hypothesis) {
  if (!pairCode) { el("pairStatus").textContent = "请先点「从 EDA 导入」完成一次配对。"; return; }
  const loc = hypothesis.location || {};
  try {
    await post("/api/eda/locate", {
      code: pairCode, session_id: sessionId,
      documentUuid: loc.document_uuid || "", documentType: loc.document_type || null,
      ref: loc.ref || "", net: loc.net || "", objectIds: loc.object_ids || [],
      summary: hypothesis.category + " · " + (loc.label || "") + " · " + hypothesis.status
    });
    el("pairStatus").textContent = "已下发定位指令，请在嘉立创 EDA 中查看高亮。";
  } catch (error) { el("pairStatus").textContent = error.message; }
}

/* --------------------------------------------------------------- report --- */
function badge(text, cls) { return node("span", text, "badge " + cls); }

function show(result, description) {
  const r = result.report;
  if (!rounds) el("history").replaceChildren();
  const article = node("article");
  const round = ++rounds;
  article.append(node("h3", "第 " + round + " 轮 · " + (result.engine === "offline" ? "确定性诊断" : "Agent 联合诊断")));
  if (description) article.append(node("p", "用户记录 · " + description, "filemeta"));
  article.append(badge(STATUS_LABEL[r.conclusion_status] || r.conclusion_status, r.conclusion_status));
  article.append(node("p", r.summary));
  const roiImages = (result.roi_images || []);
  for (const h of r.hypotheses) {
    const card = node("section", undefined, "card");
    card.append(node("h4", h.category + "疑点 · " + h.location.label));
    card.append(badge(STATUS_LABEL[h.status] || h.status, h.status));
    card.append(badge("置信度 " + h.confidence, "confidence"));
    card.append(node("p", h.observation));
    const chips = node("div", undefined, "chips");
    for (const id of h.evidence) chips.append(node("span", id, "chip"));
    card.append(chips);
    card.append(node("p", "反证：" + h.counter_evidence, "filemeta"));
    const dl = node("dl");
    for (const [label, key] of [["本板处理", "repair"], ["改版对策", "revision"], ["复测验收", "verify"]]) {
      dl.append(node("dt", label), node("dd", h[key]));
    }
    card.append(dl);
    for (const image of roiImages) {
      if (!h.evidence.includes(image.id)) continue;
      const img = document.createElement("img");
      img.className = "roi"; img.alt = image.name; img.src = "data:image/jpeg;base64," + image.data;
      card.append(img);
    }
    if (h.location.ref || h.location.net || (h.location.object_ids || []).length) {
      const btn = node("button", "在嘉立创 EDA 中定位高亮");
      btn.type = "button"; btn.onclick = () => locateInEda(h);
      card.append(btn);
    }
    article.append(card);
  }
  const checks = node("ol");
  for (const c of r.checks) {
    const li = node("li");
    li.append(node("strong", c.instruction));
    li.append(node("p", "若成立：" + c.expected_if_true, "filemeta"));
    li.append(node("p", "若不成立：" + c.expected_if_false, "filemeta"));
    checks.append(li);
  }
  article.append(node("h4", "下一步检查"), checks);
  if (r.out_of_scope_notes.length) {
    const ul = node("ul");
    for (const note of r.out_of_scope_notes) ul.append(node("li", note));
    article.append(node("h4", "超出当前材料可确认范围"), ul);
  }
  const source = node("details");
  source.append(node("summary", "本轮证据 · " + result.evidence.length + " 项"));
  const list = node("ul");
  for (const e of result.evidence) {
    list.append(node("li", e.id + " · " + e.name + (e.sha256 ? " · SHA-256 " + e.sha256 : "")));
  }
  source.append(list);
  article.append(source);
  for (const w of result.warnings) article.append(node("p", w, "warning"));
  el("history").prepend(article);
  lastMarkdown = result.markdown || lastMarkdown;
  lastJson = JSON.stringify(result, null, 2);
  el("saveMd").hidden = false; el("saveJson").hidden = false;
  el("analyze").textContent = "根据补充证据重新分析";
}

function download(name, text, type) {
  const url = URL.createObjectURL(new Blob([text], {type}));
  const a = node("a"); a.href = url; a.download = name; a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}
el("saveMd").onclick = () => download("Board-Agent-诊断报告.md", lastMarkdown, "text/markdown;charset=utf-8");
el("saveJson").onclick = () => download("Board-Agent-证据包.json", lastJson, "application/json;charset=utf-8");

/* ------------------------------------------------------------- streaming --- */
async function streamReview(payload) {
  const res = await fetch("/api/review", {method:"POST", headers:{"Content-Type":"application/json"},
    body:JSON.stringify(Object.assign({stream:true}, payload))});
  if (!res.ok) throw Error((await res.json()).error || "请求失败");
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "", result = null;
  const trace = el("trace");
  trace.replaceChildren();
  el("tracePanel").hidden = false;
  while (true) {
    const {done, value} = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, {stream:true});
    let split;
    while ((split = buffer.indexOf("\n\n")) >= 0) {
      const chunk = buffer.slice(0, split); buffer = buffer.slice(split + 2);
      const lines = chunk.split("\n");
      const name = (lines.find(l => l.startsWith("event: ")) || "event: message").slice(7);
      const data = lines.filter(l => l.startsWith("data: ")).map(l => l.slice(6)).join("");
      if (!data) continue;
      let parsed; try { parsed = JSON.parse(data); } catch (e) { continue; }
      if (name === "step") {
        const li = node("li", "调用 " + parsed.tool + " · " + (parsed.ok ? parsed.summary : "失败：" + parsed.error));
        if (!parsed.ok) li.className = "error";
        trace.append(li);
      } else if (name === "result") {
        result = parsed;
        trace.append(node("li", "生成证据校验报告"));
      } else if (name === "error") {
        throw Error(parsed.error || "诊断失败");
      }
    }
  }
  if (!result) throw Error("诊断未返回结果");
  return result;
}

el("form").onsubmit = async e => {
  e.preventDefault();
  const description = el("description").value.trim();
  if (!description && !files.size) { status("请先描述故障或添加附件。", true); return; }
  const snapshot = [...files];
  if (snapshot.reduce((n, [,v]) => n + v.file.size, 0) > 48 * 1024 * 1024) {
    status("每轮附件合计最多 48 MiB。", true); return;
  }
  const controls = [...document.querySelectorAll("#form button,#form input,#form textarea")];
  controls.forEach(c => c.disabled = true);
  status("正在读取证据并运行联合诊断…");
  try {
    const attachments = [];
    const attempted = [];
    for (const [name, entry] of snapshot) {
      if (sent.has(entry.sha)) continue;   // already stored server-side, do not re-upload
      attachments.push({name, data: await dataOf(entry.file)});
      attempted.push(entry.sha);
    }
    const result = await streamReview({
      description: description || "本轮仅添加附件",
      files: attachments,
      regions: Object.fromEntries(regions),
      pdf_pages: Object.fromEntries(pdfPages),
      eda_meta: Object.fromEntries(edaMeta),
      session_id: sessionId,
      mode: el("mode").value,
      provider_config: providerConfig()
    });
    // Only a round that actually succeeded may mark a file as already sent;
    // otherwise a failed round would silently drop its attachments on retry.
    for (const sha of attempted) sent.add(sha);
    sessionId = result.session_id || sessionId;
    sessionStorage.setItem("board-agent-session", sessionId);
    show(result, description);
    el("description").value = "";
    el("description").placeholder = "补充对上轮问题的回答、新测点或返修后的读数…";
    status("本轮已完成。可以补充读数或附件，再次分析。");
  } catch (error) { status(error.message, true); }
  finally { controls.forEach(c => c.disabled = false); }
};

el("resetCase").onclick = () => {
  pairVersion++; pairCode = ""; files.clear(); regions.clear(); pdfPages.clear(); edaMeta.clear(); sent.clear();
  renderFiles(); rounds = 0; lastMarkdown = ""; lastJson = ""; sessionId = "";
  sessionStorage.removeItem("board-agent-session");
  el("form").reset(); el("tracePanel").hidden = true;
  el("description").placeholder = "请描述故障现象、板本、测点和预期读数。";
  el("pairStatus").textContent = "";
  el("history").replaceChildren(node("p", "提交后可在这里查看结果。", "empty"));
  el("saveMd").hidden = true; el("saveJson").hidden = true;
  el("analyze").textContent = "分析故障"; status("");
};

/* --------------------------------------------------------------- config --- */
function providerConfig() {
  const mode = el("mode").value;
  if (mode === "openai_compat") {
    return {base: el("apiBase").value.trim(), key: el("apiKey").value, model: el("apiModel").value.trim()};
  }
  if (mode === "gemini") return {key: el("geminiKey").value, model: el("geminiModel").value.trim()};
  return {};
}
function syncModeFields() {
  const mode = el("mode").value;
  el("openaiFields").hidden = mode !== "openai_compat";
  el("geminiFields").hidden = mode !== "gemini";
}
el("mode").onchange = syncModeFields;
el("openConfig").onclick = () => { syncModeFields(); el("configDialog").showModal(); };
el("testConfig").onclick = async () => {
  el("configStatus").textContent = "正在测试…";
  try {
    const result = await post("/api/config/test", {mode: el("mode").value, config: providerConfig()});
    el("configStatus").textContent = (result.ok ? "连通正常 · " : "不可用 · ") + (result.detail || "")
      + (result.model ? " · " + result.model : "");
    el("configStatus").className = result.ok ? "" : "error";
  } catch (error) { el("configStatus").textContent = error.message; el("configStatus").className = "error"; }
};

/* ------------------------------------------------------------- restore --- */
async function restoreSession() {
  if (!sessionId) return;
  try {
    const res = await fetch("/api/session/" + encodeURIComponent(sessionId));
    if (!res.ok) { sessionId = ""; sessionStorage.removeItem("board-agent-session"); return; }
    const state = await res.json();
    if (state.eda_meta && typeof state.eda_meta === "object") {
      for (const [k, v] of Object.entries(state.eda_meta)) edaMeta.set(k, v);
    }
    for (const round of state.rounds || []) {
      for (const attachment of round.attachments || []) sent.add(attachment.sha256);
      if (!round.report) continue;
      const cards = (round.evidence && round.evidence.length)
        ? round.evidence
        : (round.attachments || []).map(a => ({id: a.name, name: a.name, sha256: a.sha256}));
      show({
        session_id: state.id,
        engine: (round.report.model_trace || {}).mode || "offline",
        report: round.report,
        evidence: cards,
        warnings: round.warnings || [], roi_images: [],
        markdown: round.markdown || ""
      }, round.description);
    }
    if (state.rounds && state.rounds.length) {
      status("已恢复 " + state.rounds.length + " 轮历史记录，可继续补充证据。");
    }
  } catch (error) { /* a missing session is not an error worth showing */ }
}

sessionId = sessionStorage.getItem("board-agent-session") || "";
syncModeFields();
renderFiles();
restoreSession();
