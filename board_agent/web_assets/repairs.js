"use strict";

const repairs = (() => {
  const kinds = {replace:"换件", remove:"拆件", jumper:"飞线", firmware:"固件", other:"其他"};
  const states = {planned:"待实施", applied:"已实施", verified:"已人工复核", undone:"已撤回"};
  const live = e => e.state === "applied" || e.state === "verified";
  const endpoint = "/api/field/boards";
  let board = null, bound = "", revision = 0, pending = false, offered = null, lastVersion = null;
  const changed = () => !!board && (!bound || board.version !== lastVersion);
  const note = msg => { el("repairMessage").textContent = msg || ""; };
  const label = () => board ? board.name + " · 变更 " + board.epoch + (changed() ? " · 待分析" : "") : bound ? "请刷新实物板" : "";
  const request = () => board ? {physical_id:board.id, physical_version:board.version} : {};
  const date = value => new Date(value*1000).toLocaleString("zh-CN",{hour12:false});
  function ready() {
    if (pending) { status("正在读取实物板，请稍后再试。", true); return false; }
    if ((bound && board?.id !== bound) || (board && board.source !== sessionSource)) {
      status("请打开返修面板，重新核对实物板及来源。", true);
      return false;
    }
    return true;
  }
  function reset() {
    ++revision;
    board = offered = null;
    bound = "";
    lastVersion = null;
    pending = false;
    el("boardInfo").hidden = true;
    el("repairPanel").disabled = busy;
    el("newSpecimen").open = el("repairEditor").open = false;
    el("specimen").replaceChildren(new Option("暂不绑定",""));
    el("repairList").replaceChildren();
    el("boardCard").replaceChildren();
    el("specimenName").value = "";
    clearEditor();
    note("");
  }
  function dirtyReading() {
    return measurements.some(m => !m.id) || (el("measurementEditor").open &&
      (readingInput().value.trim() || el("measurementCondition").value.trim()));
  }
  function guard() {
    if (dirtyReading()) {
      note("有尚未提交的读数。请先发送或移除，再切换实物板或更改实物状态。");
      return false;
    }
    return true;
  }
  async function transact(run) {
    if (pending) return false;
    const ticket = ++revision;
    pending = true;
    note("");
    el("repairPanel").disabled = true;
    try {
      await run(() => ticket === revision);
      return ticket === revision;
    } catch (e) {
      if (ticket === revision) {
        note(e.message);
        status(e.message,true);
      }
      return false;
    } finally {
      if (ticket === revision) {
        pending = false;
        el("repairPanel").disabled = busy;
        el("specimen").value = board?.id || bound;
      }
    }
  }
  function apply(next) {
    board = next;
    const key = board && board.id + ":" + board.epoch;
    for (const m of measurements) {
      if (!m.id) continue;
      if (m.localStale) { delete m.stale_reason; delete m.localStale; }
      if (!m.stale_reason && key && m.binding?.specimen !== key) {
        m.stale_reason = "实物板或返修状态已变化，请重新测量";
        m.localStale = true;
      }
    }
    renderMeasurements();
    render();
  }
  async function load() {
    await transact(async valid => {
      const id = bound || board?.id;
      const list = await post(endpoint, {action:"list",source:sessionSource});
      const next = id ? await post(endpoint,{action:"get",id}) : null;
      if (!valid()) return;
      if (next && next.source !== sessionSource) throw Error("模拟与实测板不能混用。");
      if (board && board.epoch !== next?.epoch && dirtyReading()) {
        throw Error("另一处已改板，旧草稿不能带入。请先清理未提交读数后刷新。");
      }
      el("specimen").replaceChildren(new Option("暂不绑定",""),
        ...list.boards.map(b => new Option(b.name + (b.scope_label ? " · " + b.scope_label : ""),b.id)));
      apply(next);
      offerIfReady();
    });
  }
  async function restore(state) {
    bound = state.physical_id || "";
    const latest = state.report || state.rounds?.filter(r => r.report).at(-1)?.report;
    lastVersion = latest?.diagnostic?.as_built?.version ?? null;
    if (bound || !el("repairPanel").hidden) await load();
  }
  function clearEditor() {
    el("repairKind").value = "replace";
    for (const id of ["repairTarget","repairBefore","repairAfter","repairNote"]) el(id).value = "";
    el("repairEditor").open = false;
  }
  function offerIfReady() {
    if (!offered) return;
    if (!board) {
      note("先选择或新建一块板，再检查并保存建议。");
      if (el("specimen").options.length < 2) el("newSpecimen").open = true;
      return;
    }
    const {h, round} = offered;
    const loc = h.location || {};
    el("repairKind").value = loc.software?.length ? "firmware" : "other";
    el("repairTarget").value = (loc.ref || loc.net || loc.label || "").slice(0,64);
    el("repairAfter").value = h.repair.slice(0,240);
    el("repairNote").value = ("来自第 " + round + " 轮建议 · " + (h.revision || "")).slice(0,320);
    el("repairEditor").open = true;
    el("repairBefore").focus();
    offered = null;
  }
  function suggest(h, round) {
    if (busy || pending) return;
    if (el("repairEditor").open && el("repairAfter").value && !confirm("要替换当前未保存的返修草稿吗？")) return;
    clearEditor();
    offered = {h,round};
    studio.panel(true, "repairs");
  }
  async function select(id) {
    if (!guard()) { el("specimen").value = board?.id || ""; return; }
    if (bound) return;
    await transact(async valid => {
      const next = id ? await post(endpoint,{action:"get",id}) : null;
      if (!valid()) return;
      if (next && next.source !== sessionSource) throw Error("模拟与实测板不能混用。");
      clearEditor();
      apply(next);
      offerIfReady();
    });
  }
  async function create() {
    const name = el("specimenName").value.trim();
    if (!name) return note("请填写唯一的板号或序列号。");
    if (bound || !guard()) return;
    await transact(async valid => {
      const next = await post(endpoint,{action:"create",name,source:sessionSource});
      if (!valid()) return;
      el("specimen").add(new Option(next.name,next.id));
      el("specimenName").value = "";
      el("newSpecimen").open = false;
      clearEditor();
      apply(next);
      offerIfReady();
    });
  }
  async function save(fields, physicalChange) {
    if (!board || pending || busy || (physicalChange && !guard())) return;
    if (physicalChange && !confirm("请确认已在「" + board.name + "」上完成这次操作。之前的实测将失效，旧波形仅保留在历史中。")) return;
    await transact(async valid => {
      const next = await post(endpoint,{id:board.id, version:board.version, ...fields});
      if (!valid()) return;
      if (fields.action === "add") clearEditor();
      apply(next);
      status(physicalChange ? "实物状态已更新，请补充返修后的证据。" : "已保存到本机返修档案。");
    });
  }
  function add(state) {
    const data = {action:"add", state, kind:el("repairKind").value};
    for (const k of ["Target","Before","After","Note"]) {
      const input = el("repair"+k);
      if (k !== "Note" && !input.value.trim()) {
        note("请补全位置、改前及改后的实际情况。");
        input.focus();
        return;
      }
      data[k.toLowerCase()] = input.value.trim();
    }
    return save(data, state === "applied");
  }
  function evidenceText(proof) {
    return "变更 " + proof.epoch + " · 第 " + proof.round + " 轮 · " + proof.measurement_id + " · " + proof.reading;
  }
  function entryCard(e) {
    const card = node("article",undefined,"repairEntry " + e.state);
    const heading = node("div",undefined,"row guideTop");
    heading.append(node("strong",e.target),node("small",kinds[e.kind] + " · " + states[e.state]));
    card.append(heading,node("p", e.before + " → " + e.after));
    if (e.note) card.append(node("small",e.note));
    if (e.proof) {
      card.append(node("small",evidenceText(e.proof)));
      if (e.proof.epoch !== board.epoch && live(e))
        card.append(node("small","之后又有改动，请核对当前状态。","warning"));
    }
    const row = node("div",undefined,"actions");
    const change = (state, measurement_id) => save({action:"transition", entry:e.id, state, session_id:sessionId,
      measurement_id}, state === "applied" || state === "undone" && live(e));
    if (e.state === "planned") row.append(button("登记已实施", () => change("applied"), "applyRepair"));
    if (e.state === "applied") {
      const readings = measurements.filter(m => m.id && m.verified && !m.stale_reason
        && m.binding?.specimen === board.id + ":" + board.epoch);
      if (readings.length) {
        const pick = node("select");
        pick.setAttribute("aria-label","复核读数 · " + e.target);
        pick.append(new Option("选择复核读数…",""), ...readings.map(m => new Option(m.id + " · " + m.label,m.id)));
        card.append(pick);
        row.append(button("人工复核", () => {
          if (!pick.value) { pick.focus(); return note("请选择与改动相关的实测读数。"); }
          if (confirm("确认这条读数可以复核 " + e.target + " 的改动？这不会更改诊断结论。"))
            change("verified", pick.value);
        },"verifyRepair"));
      } else card.append(node("small","提交改后实测，再选择读数进行人工复核。"));
    }
    if (e.state !== "undone") row.append(button(live(e) ? "已恢复原状" : "撤回建议", () => change("undone"),"quiet undoRepair"));
    const log = node("details");
    log.append(node("summary","操作记录 · " + e.events.length));
    for (const step of e.events) log.append(node("small",date(step.time)+" · "+states[step.state]));
    card.append(row,log);
    return card;
  }
  function render() {
    const mock = sessionSource === "synthetic";
    el("ledgerTitle").textContent = mock ? "模拟板档案" : "实物板档案";
    el("specimen").value = bound || board?.id || "";
    el("specimen").disabled = !!bound;
    el("newSpecimen").hidden = !!bound;
    el("specimenNote").textContent = bound ? "当前诊断已绑定。换板请新建诊断。"
      : board ? "下次发送后绑定到此板，之前未绑定的读数需要重测。" : "同一设计的不同样板请分别建档。";
    el("boardInfo").hidden = !board;
    const list = el("repairList"), info = el("boardCard");
    list.replaceChildren();
    info.replaceChildren();
    if (!board) return;
    const current = board.entries.filter(live).length;
    info.append(node("strong",board.name),node("small","变更 " + board.epoch + " · " + current + " 项生效 · " +
      board.entries.filter(e => e.state === "planned").length + " 项建议"),
      node("small",board.scope_label || (mock ? "仅模拟演练" : "尚未关联工程")));
    if (!board.entries.length) list.append(node("p","还没有改动。可登记换件、拆件、飞线或临时固件。","emptyLedger"));
    for (const e of [...board.entries].reverse()) list.append(entryCard(e));
    el("boardCsv").disabled = !current;
    el("boardLog").disabled = !board.entries.length;
  }
  function snapshot(view) {
    const panel = node("section",undefined,"physicalSnapshot");
    const row = node("div",undefined,"row guideTop");
    row.append(node("strong",view.name + " · 变更 " + view.epoch),
      button("返修档案",() => studio.panel(true,"repairs"),"quiet"));
    panel.append(row, node("small","本轮快照 · " + view.active.length + " 项生效 · " + view.planned + " 项待实施"));
    for (const e of view.active) {
      const item = node("div",undefined,"physicalDelta");
      item.append(node("strong", e.target + " · " + e.before + " → " + e.after),
        node("small","原图 " + (e.design.join(" / ") || "未匹配") + " · " + states[e.state]));
      if (e.proof) item.append(node("small",evidenceText(e.proof)));
      panel.append(item);
    }
    if (view.next) panel.append(node("p",view.next,"physicalNote"));
    return panel;
  }
  function exportChanges() {
    const csv = x => {
      const s = String(x ?? "");
      return '"' + (/^\s*[=+\-@\t\r]/.test(s) ? "'" : "") + s.replaceAll('"','""') + '"';
    };
    const rows = [["样板","数据来源","关联工程","实物变更序号","类型","位置","改前","改后","状态","复核会话","复核依据","备注","改版评审"]];
    for (const e of board.entries.filter(live)) rows.push([board.name,board.source === "synthetic" ? "模拟" : "实测",
      board.scope_label,board.epoch,kinds[e.kind],e.target,e.before,e.after,states[e.state],e.proof?.session_id || "",
      e.proof ? evidenceText(e.proof) : "待复核",e.note,"待人工评审"]);
    download("Board-Agent-改版清单-" + board.id.slice(0,6) + ".csv","\ufeff" +
      rows.map(r => r.map(csv).join(",")).join("\r\n"),"text/csv;charset=utf-8");
  }
  function exportLog() {
    const safe = s => String(s).replace(/[\\\x60_*<>\[\]#|]/g,"\\$&");
    const rows = ["# 返修记录 · " + safe(board.name),"",board.source === "synthetic" ? "模拟数据，仅用于演练。" :
      "人工登记，原设计未改写。复核记录不代表整板验收通过。","",board.scope_label + " · 变更 " + board.epoch,""];
    for (const e of board.entries) {
      rows.push("## " + safe(e.target) + " · " + kinds[e.kind] + " · " + states[e.state],"",
        safe(e.before) + " → " + safe(e.after),"");
      if (e.note) rows.push(safe(e.note),"");
      if (e.proof) rows.push("复核依据 · " + safe(evidenceText(e.proof)) + " · 会话 " + e.proof.session_id,"");
      for (const step of e.events) rows.push("- " + date(step.time)+" · 变更 "+step.epoch+" · "+states[step.state]);
      rows.push("");
    }
    download("Board-Agent-返修记录-" + board.id.slice(0,6) + ".md",rows.join("\n"),"text/markdown;charset=utf-8");
  }
  function start() {
    el("specimen").onchange = e => select(e.target.value);
    el("createSpecimen").onclick = create;
    el("reloadBoard").onclick = load;
    el("repairKind").onchange = e => {
      if (e.target.value === "remove" && !el("repairAfter").value) el("repairAfter").value = "拆除，未装";
    };
    el("repairPanel").onkeydown = e => {
      if (e.key === "Enter" && e.target.tagName === "INPUT" && !e.isComposing) {
        e.preventDefault();
        if (e.target.id === "specimenName") create();
      }
    };
    el("addPlan").onclick = () => add("planned");
    el("addApplied").onclick = () => add("applied");
    el("boardCsv").onclick = exportChanges;
    el("boardLog").onclick = exportLog;
  }
  return {start, ready, reset, load, request, label, restore, snapshot, suggest, changed};
})();
