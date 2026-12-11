"use strict";
// Board Agent extension — bidirectional bridge with the local diagnosis desk.
//
// Outbound: connect once, then sync the whole project (every schematic page and
// every PCB) or just the current page.  Every document carries its project and
// board identity so the desk can refuse cross-board assertions.
//
// Inbound: the desk can push read-only `locate` commands; the extension opens
// the target document, selects the suspect component/net/primitive and zooms
// to it.  Nothing here ever writes to the design.
var edaEsbuildExportName = (() => {
  const desk = "http://127.0.0.1:8765";
  const state = { code: "", timer: null, busy: false };

  function toast(message) {
    try { eda.sys_Message.showToastMessage(message); } catch (error) { /* ignore */ }
  }

  function fail(error) {
    const message = String((error && error.message) || error);
    eda.sys_Dialog.showInformationMessage(
      message + " 请确认本机诊断台已启动、连接码有效，且扩展已获得外部交互权限。",
      "Board Agent");
  }

  async function post(path, payload) {
    const res = await eda.sys_ClientUrl.request(desk + path, "POST",
      JSON.stringify(payload), { headers: { "Content-Type": "application/json" } });
    let body = {};
    try { body = await res.json(); } catch (error) { body = {}; }
    if (!res.ok) throw new Error(body.error || ("请求失败 " + path));
    return body;
  }

  function openDesk() {
    eda.sys_Window.open(desk + "/", "_blank");
  }

  async function askCode(title) {
    return new Promise(resolve => {
      eda.sys_Dialog.showInputDialog("粘贴诊断台「从 EDA 导入」显示的连接码。", "",
        title, "text", "", {}, code => resolve(code ? String(code).trim() : ""));
    });
  }

  async function ensureCode() {
    if (state.code) return state.code;
    const code = await askCode("连接诊断台");
    if (!code) throw new Error("未输入连接码。");
    state.code = code;
    startPolling();
    return code;
  }

  async function connectDesk() {
    try {
      const code = await askCode("连接诊断台（一次配对）");
      if (!code) return;
      state.code = code;
      startPolling();
      toast("已连接诊断台，可继续一键同步或发送当前图页。");
    } catch (error) { fail(error); }
  }

  function startPolling() {
    if (state.timer) return;
    state.timer = setInterval(pollOnce, 2000);
  }

  async function pollOnce() {
    if (state.busy || !state.code) return;
    state.busy = true;
    try {
      const result = await post("/api/eda/poll", { code: state.code });
      if (result && result.command) await locate(result.command);
    } catch (error) {
      if (/连接码无效|已过期/.test(String(error.message || error))) {
        state.code = "";
        clearInterval(state.timer);
        state.timer = null;
        toast("连接码已过期，请重新连接诊断台。");
      }
    } finally {
      state.busy = false;
    }
  }

  async function currentDocument() {
    const doc = await eda.dmt_SelectControl.getCurrentDocumentInfo();
    if (!doc || ![1, 3].includes(doc.documentType)) {
      throw new Error("请先激活原理图页或 PCB。");
    }
    return doc;
  }

  async function readSource(expectedUuid) {
    const source = await eda.sys_FileManager.getDocumentSource();
    if (!source) throw new Error("当前页没有可读取的源码。");
    if (expectedUuid) {
      const current = await eda.dmt_SelectControl.getCurrentDocumentInfo();
      if (expectedUuid !== current?.uuid) throw new Error("图页已切换，请重新发送。");
    }
    return source;
  }

  async function projectContext() {
    let project = null;
    try { project = await eda.dmt_Project.getCurrentProjectInfo(); } catch (error) { project = null; }
    const boardBySchematic = new Map();
    for (const item of (project && project.data) || []) {
      if (item && item.schematic && item.pcb) {
        boardBySchematic.set(item.schematic.uuid, item.name || "");
      }
    }
    return {
      projectUuid: (project && project.uuid) || "",
      projectName: (project && project.name) || "",
      boardBySchematic: boardBySchematic
    };
  }

  async function sendDocument(code, uuid, documentType, title, boardName, context) {
    const tabId = await eda.dmt_EditorControl.openDocument(uuid);
    if (!tabId) throw new Error("无法打开图页 " + uuid + "。");
    await eda.dmt_EditorControl.activateDocument(tabId);
    if (eda.dmt_EditorControl.waitForDocumentReady) {
      await eda.dmt_EditorControl.waitForDocumentReady(tabId, 15000);
    }
    const source = await readSource(uuid);
    return post("/api/eda/send", {
      code: code,
      type: documentType,
      uuid: uuid,
      source: source,
      title: title || "",
      projectUuid: context.projectUuid,
      projectName: context.projectName,
      boardName: boardName || ""
    });
  }

  async function markBatchDone(code) {
    try { await post("/api/eda/batch", { code: code }); } catch (error) { /* non fatal */ }
  }

  async function sendPage() {
    try {
      const code = await ensureCode();
      const doc = await currentDocument();
      const context = await projectContext();
      let boardName = "";
      if (doc.documentType === 3) {
        const pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
        const match = (pcbs || []).find(p => p.uuid === doc.uuid);
        boardName = (match && match.parentBoardName) || "";
      } else {
        const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
        const match = (pages || []).find(p => p.uuid === doc.uuid);
        if (match) boardName = context.boardBySchematic.get(match.parentSchematicUuid) || "";
      }
      await sendDocument(code, doc.uuid, doc.documentType, doc.name || "", boardName, context);
      await markBatchDone(code);
      toast("当前图页已加入本机诊断台。");
    } catch (error) { fail(error); }
  }

  async function syncProject() {
    try {
      const code = await ensureCode();
      const context = await projectContext();
      const pcbs = await eda.dmt_Pcb.getAllPcbsInfo();
      const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
      if (!(pcbs || []).length && !(pages || []).length) {
        throw new Error("当前工程没有可同步的原理图页或 PCB。");
      }
      // Restrict sync to the active board when a project contains multiple
      // boards so a single pairing code never collides on board identity.
      let targetBoard = "";
      try {
        const active = await eda.dmt_SelectControl.getCurrentDocumentInfo();
        if (active && active.documentType === 3) {
          const m = (pcbs || []).find(p => p.uuid === active.uuid);
          targetBoard = (m && m.parentBoardName) || "";
        } else if (active && active.documentType === 1) {
          const m = (pages || []).find(p => p.uuid === active.uuid);
          if (m) targetBoard = context.boardBySchematic.get(m.parentSchematicUuid) || "";
        }
      } catch (error) { targetBoard = ""; }
      if (!targetBoard) {
        targetBoard = ((pcbs || []).find(p => p.parentBoardName) || {}).parentBoardName
          || [...context.boardBySchematic.values()].find(Boolean) || "";
      }
      const targetPages = (pages || []).filter(page => {
        const b = context.boardBySchematic.get(page.parentSchematicUuid) || "";
        return !targetBoard || !b || b === targetBoard;
      });
      const targetPcbs = (pcbs || []).filter(pcb => {
        const b = pcb.parentBoardName || "";
        return !targetBoard || !b || b === targetBoard;
      });
      let sent = 0;
      for (const page of targetPages) {
        const boardName = context.boardBySchematic.get(page.parentSchematicUuid) || targetBoard;
        await sendDocument(code, page.uuid, 1, page.name || "", boardName, context);
        sent += 1;
      }
      for (const pcb of targetPcbs) {
        await sendDocument(code, pcb.uuid, 3, pcb.name || "", pcb.parentBoardName || targetBoard, context);
        sent += 1;
      }
      await markBatchDone(code);
      toast("已同步 " + sent + " 个图页" + (targetBoard ? "（" + targetBoard + "）" : "") + "到本机诊断台。");
    } catch (error) { fail(error); }
  }

  async function locate(command) {
    try {
      const tabId = await eda.dmt_EditorControl.openDocument(command.documentUuid);
      if (!tabId) {
        throw new Error("目标图页不存在或当前打开了其他工程，未做任何选择。");
      }
      await eda.dmt_EditorControl.activateDocument(tabId);
      if (eda.dmt_EditorControl.waitForDocumentReady) {
        await eda.dmt_EditorControl.waitForDocumentReady(tabId, 15000);
      }
      const control = command.documentType === 3 ? eda.pcb_SelectControl
        : eda.sch_SelectControl;
      if (!control) throw new Error("当前 EDA 版本缺少选择控制接口，无法反向定位。");
      // clearSelected / doCrossProbeSelect / doSelectPrimitives all return a
      // Promise<boolean>; without await an unselected target would be reported
      // as located because the Promise object itself is truthy.
      await control.clearSelected();
      let selected = false;
      if (command.objectIds && command.objectIds.length) {
        selected = Boolean(await control.doSelectPrimitives(command.objectIds));
      }
      if (!selected && (command.ref || command.net)) {
        selected = Boolean(await control.doCrossProbeSelect(
          command.ref ? [command.ref] : undefined,
          undefined,
          command.net ? [command.net] : undefined,
          true, true));
      }
      if (!selected) throw new Error("未能在图页中选中目标对象，可能已被删除。");
      if (eda.dmt_EditorControl.zoomToSelectedPrimitives) {
        await eda.dmt_EditorControl.zoomToSelectedPrimitives(tabId);
      }
      toast(command.summary || "已在嘉立创 EDA 中定位疑点。");
    } catch (error) {
      toast("定位失败：" + String(error.message || error));
    }
  }

  return { openDesk: openDesk, connectDesk: connectDesk, syncProject: syncProject, sendPage: sendPage };
})();
