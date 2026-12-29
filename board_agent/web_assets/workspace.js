"use strict";

// The workbench is built on top of the existing review, evidence and EDA controllers.
// Initialization is explicit so that all three are ready before the first render.
const studio = (() => {
  const narrow = matchMedia("(max-width: 1000px)");
  const compact = matchMedia("(max-width: 819px)");
  const library = [
    ["TPS54331 降压电源", ["A", "C"]],
    ["STM32F103 最小系统", ["B", "D", "E"]],
    ["固件与总线调试", ["F1", "F2", "G", "H", "I"]]
  ];
  let catalog = {projects: [], sessions: []}, selected = "", generation = 0;
  let activeEntry = null, editAction, lastPanel = "files", activeGroup = "";
  let returnFocus = null, editKey = "", initialized = false;
  const read = (name, session = false) => {
    try { return (session ? sessionStorage : localStorage).getItem("board-desk-" + name) || ""; }
    catch { return ""; }
  };
  const save = (name, value, session = false) => {
    try { (session ? sessionStorage : localStorage).setItem("board-desk-" + name, value); }
    catch { /* Private browsing can disable storage. */ }
  };
  const collapsed = new Set(read("folds").split(",").filter(Boolean));
  const icon = name => {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg"), use = document.createElementNS(ns, "use");
    svg.setAttribute("class", "ico i-" + name);
    svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", "#i-" + name);
    svg.append(use);
    return svg;
  };
  const withIcon = (name, title, run, cls = "iconBtn") => {
    const b = button(undefined, run, cls);
    b.append(icon(name));
    b.setAttribute("aria-label", title);
    b.title = title;
    return b;
  };
  function prettyDate(value) {
    const d = new Date(value < 1e12 ? value * 1000 : value);
    if (isNaN(d)) return "";
    const today = new Date();
    if (d.toDateString() === today.toDateString())
      return d.toLocaleTimeString("zh-CN", {hour: "2-digit", minute: "2-digit", hour12: false});
    return (today.getFullYear() === d.getFullYear() ? "" : d.getFullYear() + "/") +
      (d.getMonth() + 1) + "/" + d.getDate();
  }
  function groupKey(row) {
    if (row.project_id && catalog.projects.some(item => item.id === row.project_id)) return row.project_id;
    if (row.source === "synthetic") return ":samples";
    return row.project_ref || row.project_name ? ":eda:" + (row.project_ref || row.project_name) : "";
  }
  function groupName(key, row) {
    if (!key) return "我的诊断";
    if (key === ":samples") return "模拟诊断";
    return catalog.projects.find(p => p.id === key)?.name || row?.project_name || "EDA 工程";
  }
  function sessionTitle(row) {
    return row.title || row.sample_name || (row.initial_title || row.summary).replace(/^【[^】]+】/, "").trim().slice(0, 50) || "未命名诊断";
  }
  let savedExclusions = new Set();
  function saved() { savedExclusions = new Set(excluded); }
  function dirty() {
    return description.value.trim() || repairs.changed() || excludedMeasurementIds.size ||
      excluded.size !== savedExclusions.size || [...excluded].some(sha => !savedExclusions.has(sha)) ||
      measurements.some(m => !m.id) || [...files.values()].some(entry => !sent.has(entry.sha)) ||
      (el("measurementEditor").open && (el("measurementPoint").value.trim() || readingInput().value.trim()));
  }
  function allowSwitch() {
    if (busy || receiving) return false;
    if (!dirty()) return true;
    const ram = [...files.values()].some(entry => entry.memoryOnly);
    return confirm(ram
      ? "切换后会清空未提交的内容和仅在内存中的文件。已保存的报告仍可查看，继续分析时需重新选择这些文件。确定切换吗？"
      : "切换后会清空当前未提交的内容。确定继续吗？");
  }
  function project(key) {
    selected = key || "";
    save("project", selected, true);
  }
  function closeNavigation() {
    if (narrow.matches) sidebar(false);
    panel(false);
    closeMenus();
  }
  function newSession(key = selected, checked = false) {
    if (!checked && !allowSwitch()) return false;
    closeNavigation();
    clearWorkspaceState();
    saved();
    project(key);
    activeEntry = null;
    paint();
    description.focus();
    return true;
  }
  async function openSession(row) {
    if (busy || receiving) return;
    if (row.id === sessionId) {
      el("historyDialog").close();
      closeNavigation();
      return;
    }
    if (!allowSwitch()) return;
    el("historyDialog").close();
    closeNavigation();
    await restoreSession(row.id, true);
  }
  function sessionButton(row, search = false) {
    const b = button(undefined, () => openSession(row), search ? "sessionItem" : "sessionEntry");
    const title = sessionTitle(row), group = groupName(groupKey(row), row);
    const state = statusLabels[row.conclusion_status] || "待验证";
    const text = title + " · " + row.rounds + " 轮 · " + state;
    b.title = text;
    b.setAttribute("aria-label", text);
    if (row.id === sessionId) b.setAttribute("aria-current", "true");
    const label = node("span", title, "entryName");
    const stamp = node("small", prettyDate(row.updated), "stamp");
    if (search) {
      const top = node("div", undefined, "row");
      top.append(label, stamp);
      b.id = "session-" + row.id;
      b.append(top, node("small", [group, row.rounds + " 轮", state,
        row.source === "synthetic" ? "模拟数据" : ""].filter(Boolean).join(" · ")));
      if (row.summary !== title) b.append(node("span", row.summary, "searchSummary"));
    } else {
      b.dataset.session = row.id;
      if (row.pinned) b.append(icon("pin"));
      else b.append(node("span", undefined, "statusDot " + row.conclusion_status));
      b.append(label, node("small", String(row.rounds) + " 轮", "roundsMeta"), stamp);
    }
    return b;
  }
  function folder(container, key, title, kind, count, openByDefault) {
    const wrapper = node("div", undefined, "folderGroup");
    const header = node("div", undefined, "folderHead");
    const toggle = button(undefined, () => setOpen(children.hidden), "folderToggle");
    const children = node("div", undefined, "folderChildren");
    const foldKey = encodeURIComponent(key || "home");
    const setOpen = (open, remember = true) => {
      children.hidden = !open;
      toggle.setAttribute("aria-expanded", String(open));
      if (remember) {
        if (open === openByDefault) collapsed.delete(foldKey);
        else collapsed.add(foldKey);
        save("folds", [...collapsed].join(","));
      }
    };
    toggle.title = title;
    toggle.append(icon("arrow"), icon("folder"), node("span", title));
    header.append(toggle);
    if (count) header.append(node("small", count, "groupCount"));
    if (kind === "named" || kind === "default") {
      const actions = node("div", undefined, "folderActions");
      if (kind === "named") {
        actions.append(withIcon("more", "管理项目 " + title, () => organize("rename", key)));
      }
      actions.append(withIcon("plus", "在" + title + "中新建诊断", () => newSession(key)));
      header.append(actions);
    }
    const current = kind !== "example" && key === activeGroup;
    if (current) wrapper.classList.add("currentGroup");
    setOpen(collapsed.has(foldKey) ? !openByDefault : openByDefault, false);
    wrapper.append(header, children);
    container.append(wrapper);
    return children;
  }
  function paint() {
    if (!initialized) return;
    const root = el("projectTree"), examplesRoot = el("starterTree");
    root.replaceChildren();
    examplesRoot.replaceChildren();
    activeEntry = catalog.sessions.find(s => s.id === sessionId) || null;
    if (activeEntry) project(activeEntry.project_id);
    activeGroup = activeEntry ? groupKey(activeEntry) : demo ? ":samples" : selected;
    const groups = new Map(catalog.projects.map(p => [p.id, {name: p.name, kind: "named", rows: []}]));
    for (const row of catalog.sessions) {
      const key = groupKey(row);
      if (!groups.has(key)) groups.set(key, {name: groupName(key, row), kind: key ? "auto" : "default", rows: []});
      groups.get(key).rows.push(row);
    }
    if (!groups.has("")) groups.set("", {name: "我的诊断", kind: "default", rows: []});
    for (const [key, group] of groups) {
      const {rows, name, kind} = group;
      const target = folder(root, key, name, kind, rows.length, true);
      rows.sort((a,b) => Number(b.pinned) - Number(a.pinned));
      if (!sessionId && !demo && selected === key) {
        const draft = button(undefined, () => { closeNavigation(); description.focus(); }, "sessionEntry currentDraft");
        draft.append(icon("chat"), node("span", "新建诊断", "entryName"));
        draft.setAttribute("aria-current", "true");
        target.append(draft);
      }
      if (!rows.length && !target.childElementCount) {
        target.append(button("新建诊断", () => newSession(key), "emptyGroup"));
      }
      for (const row of rows) {
        const line = node("div", undefined, "entryLine");
        line.append(sessionButton(row), withIcon("more", "整理 " + sessionTitle(row), () => organize("organize", row.id)));
        target.append(line);
      }
    }
    for (const [idx, [name, ids]] of library.entries()) {
      const target = folder(examplesRoot, "example-" + idx, name, "example", ids.length, idx < 2);
      for (const id of ids) {
        const b = button(undefined, () => sample(id), "sampleRow");
        b.title = "载入模拟案例 " + id + " · " + examples[id][1];
        b.append(icon("chat"), node("span", examples[id][0]));
        b.dataset.example = id;
        if (demo?.id === id && !rounds) b.setAttribute("aria-current", "true");
        target.append(b);
      }
    }
    const title = activeEntry ? sessionTitle(activeEntry) : demo?.title || (rounds ? "当前诊断" : "新建诊断");
    const projectTitle = groupName(activeGroup, activeEntry);
    el("sessionName").textContent = el("sessionName").title = title;
    el("projectName").textContent = projectTitle;
    el("projectSwitch").title = projectTitle + " · 切换项目";
    el("editSession").hidden = !activeEntry;
    document.title = title + " · Board Agent";
  }
  async function refresh() {
    const ticket = ++generation;
    try {
      const next = await getJson("/api/workspace");
      if (ticket !== generation) return;
      catalog = next;
      if (selected && !next.projects.some(p => p.id === selected)) project("");
      el("treeError").hidden = true;
      paint();
    } catch (error) {
      if (ticket !== generation) return;
      el("treeError").hidden = false;
      el("treeError").textContent = error.message;
    }
  }
  function suggestFolder(name) {
    const field = el("groupFolderField");
    el("groupFolder").checked = false;
    field.hidden = !!(sessionId || demo || selected || !name || name.length > 64);
    const exists = catalog.projects.some(p => p.name === name);
    el("groupFolderLabel").textContent = (exists ? "归入已有项目" : "在侧栏创建项目") + "「" + name + "」";
  }
  async function useFolder(name) {
    if (!el("groupFolder").checked || el("groupFolderField").hidden || sessionId || demo || selected) return;
    let id = catalog.projects.find(p => p.name === name)?.id;
    if (!id) id = (await post("/api/workspace", {action: "create", name})).project_id;
    project(id);
    await refresh();
  }
  async function completed(fresh) {
    saved();
    if (fresh && selected && !demo) {
      try { await post("/api/workspace", {action: "organize", session_id: sessionId, project_id: selected}); }
      catch (error) { status("诊断已保存，暂未移入项目。" + error.message, true); }
    }
    await refresh();
    save("projects", Date.now());
    const current = el("projectTree").querySelector('[aria-current="true"]');
    if (current) {
      const group = current.closest(".folderChildren");
      if (group?.hidden) group.previousElementSibling.querySelector(".folderToggle").click();
      current.scrollIntoView({block: "nearest"});
    }
  }

  function organize(action, key = "") {
    if (busy || receiving) return;
    const dlg = el("organizeDialog"), name = el("organizeName"), isSession = action === "organize";
    const row = catalog.sessions.find(s => s.id === key);
    if (isSession && !row) return;
    editAction = action;
    editKey = key;
    el("organizeTitle").textContent = isSession ? "整理诊断" : action === "create" ? "新建项目" : "管理项目";
    el("saveOrganization").textContent = action === "create" ? "创建" : "保存";
    el("nameField").firstElementChild.textContent = isSession ? "诊断标题" : "项目名称";
    name.required = !isSession;
    name.value = isSession ? sessionTitle(row) : catalog.projects.find(p => p.id === key)?.name || "";
    name.placeholder = isSession ? "留空时使用自动标题" : "例如，电机控制板 Rev B";
    el("dissolveProject").hidden = action !== "rename";
    el("moveField").hidden = el("pinField").hidden = !isSession;
    el("pinSession").checked = Boolean(row?.pinned);
    el("projectSelect").replaceChildren(new Option("自动按工程归类", ""),
      ...catalog.projects.map(p => new Option(p.name, p.id)));
    el("projectSelect").value = row?.project_id || "";
    el("organizeNote").textContent = isSession ? "只更新侧栏中的显示和归类，原始报告内容保持不变。"
      : "项目用于整理本机诊断。每次新建诊断都需要单独选择证据。";
    el("organizeError").textContent = "";
    dlg.showModal();
    name.select();
  }
  async function saveOrganization(action) {
    if (el("saveOrganization").disabled) return;
    const payload = {action, project_id: editKey, name: el("organizeName").value.trim()};
    if (action === "organize") {
      Object.assign(payload, {session_id: editKey, title: payload.name, pinned: el("pinSession").checked,
        project_id: el("projectSelect").value});
    }
    if (action === "dissolve" && !confirm("移除项目后，已有诊断将按工程自动归类，记录和附件都会保留。确定移除吗？")) return;
    el("saveOrganization").disabled = el("dissolveProject").disabled = true;
    try {
      const result = await post("/api/workspace", payload);
      save("projects", Date.now());
      if (action === "create" && !rounds && !demo) project(result.project_id);
      if (action === "dissolve" && selected === editKey) project("");
      await refresh();
      el("organizeDialog").close();
      if (action === "create") {
        if (narrow.matches) sidebar(false);
        if ((rounds || demo) && !dirty()) newSession(result.project_id, true);
        else if (!rounds && !demo) description.focus();
        else status("项目已创建。当前草稿已保留，稍后可在侧栏新建诊断。");
      }
    } catch (err) { el("organizeError").textContent = err.message; }
    finally { el("saveOrganization").disabled = el("dissolveProject").disabled = false; }
  }
  function switcher() {
    if (busy || receiving) return;
    if (activeEntry) return organize("organize", sessionId);
    const list = el("switchList");
    list.replaceChildren();
    for (const p of [{id: "", name: "我的诊断"}, ...catalog.projects]) {
      const b = button(undefined, () => {
        if (demo) {
          if (!newSession(p.id)) return;
        } else { project(p.id); paint(); }
        el("switchDialog").close();
        description.focus();
      });
      b.append(icon("folder"), node("span", p.name), node("span", undefined, "grow"));
      if (selected === p.id && !demo) b.append(icon("check"));
      list.append(b);
    }
    el("switchDialog").showModal();
  }
  function search() {
    const terms = el("historyQuery").value.trim().toLowerCase().split(/\s+/);
    const list = el("sessionList"), message = el("historyStatus");
    const rows = catalog.sessions.filter(row => {
      const haystack = [sessionTitle(row), groupName(groupKey(row), row), row.board, row.summary, row.sample_name,
        row.source === "synthetic" ? "模拟数据" : ""].join(" ").toLowerCase();
      return terms.every(term => haystack.includes(term));
    });
    list.replaceChildren(...rows.map(row => sessionButton(row, true)));
    message.textContent = rows.length ? rows.length + " 条诊断" : catalog.sessions.length ? "没有匹配的诊断。" : "暂无已完成的诊断。";
  }
  async function openSearch() {
    if (busy || receiving) return;
    el("historyQuery").value = "";
    el("historyDialog").showModal();
    el("historyQuery").focus();
    search();
    await refresh();
    if (!el("treeError").hidden) {
      try { catalog.sessions = (await getJson("/api/sessions")).sessions; }
      catch { el("historyStatus").textContent = "无法读取诊断历史，请检查本机服务。"; return; }
    }
    search();
  }
  function applyTheme(theme) {
    const light = theme === "light";
    document.documentElement.dataset.theme = light ? "light" : "dark";
    const b = el("themeToggle");
    b.replaceChildren(icon(light ? "moon" : "sun"));
    b.setAttribute("aria-label", b.title = light ? "切换深色模式" : "切换浅色模式");
  }
  function syncOverlay() {
    const nav = narrow.matches && el("studio").classList.contains("navOpen");
    const drawer = compact.matches && !el("evidenceDrawer").hidden;
    el("scrim").hidden = !nav && !drawer;
    el("desk").inert = nav;
    el("canvas").inert = el("desk").querySelector(".appHeader").inert = drawer;
    el("sidebar").inert = narrow.matches && !nav;
    el("sidebar").setAttribute("aria-hidden", String(narrow.matches ? !nav : el("studio").classList.contains("navCollapsed")));
    el("showSidebar").setAttribute("aria-expanded", String(nav));
  }
  function sidebar(open) {
    if (narrow.matches) {
      if (open) panel(false);
      el("studio").classList.toggle("navOpen", open);
    } else {
      el("studio").classList.toggle("navCollapsed", !open);
      save("nav", open ? "open" : "closed");
    }
    syncOverlay();
    el(open ? "hideSidebar" : "showSidebar").focus();
  }
  function panel(open = true, which = lastPanel, focus = true) {
    const drawer = el("evidenceDrawer");
    const hidden = drawer.hidden;
    if (open && hidden) returnFocus = document.activeElement;
    if (open) {
      el("studio").classList.remove("navOpen");
      if (which === "guide" && el("guideTab").hidden) which = "files";
      lastPanel = which;
      for (const [key, target] of [["files","filesTab"],["readings","readingsTab"],["guide","guideTab"],["repairs","repairTab"]]) {
        const tab = el(target), active = key === which;
        el(tab.getAttribute("aria-controls")).hidden = !active;
        tab.setAttribute("aria-pressed", String(active));
      }
      if (which === "guide") guidance.render();
      if (which === "repairs") repairs.load();
    }
    drawer.hidden = !open;
    el("form").classList.toggle("drawerOpen", open);
    el("toggleEvidence").setAttribute("aria-expanded", String(open));
    el("toggleEvidence").setAttribute("aria-label", open ? "收起证据面板" : "打开证据面板");
    syncOverlay();
    if (focus && open && hidden) el("closeEvidence").focus();
    if (!open && !hidden && focus) {
      (returnFocus?.isConnected && !returnFocus.closest("[hidden]") ? returnFocus : el("toggleEvidence")).focus();
    }
    if (open && which === "files") window.dispatchEvent(new Event("resize"));
    resize();
  }
  function readings(edit) {
    panel(true, "readings");
    if (edit) {
      el("measurementEditor").open = true;
      el("measurementPoint").focus();
    }
  }
  function sample(id) {
    el("exampleDialog").close();
    closeNavigation();
    loadSample(id);
  }
  function closeMenus(except) {
    for (const item of document.querySelectorAll(".popup[open]")) {
      if (item !== except) item.open = false;
    }
  }
  function resize() {
    if (!initialized) return;
    const input = el("description");
    input.style.height = "auto";
    const limit = Math.min(200, Math.max(80, innerHeight * .22));
    input.style.height = Math.min(input.scrollHeight + 2, limit) + "px";
    el("charCount").hidden = input.value.length < 500;
    el("canvas").classList.toggle("hasText", !!input.value.trim());
    el("composer").classList.toggle("ready", !!(input.value.trim() || files.size || measurements.length || excluded.size || repairs.changed()));
  }
  function syncMode() {
    const forced = !!demo && el("demoOffline").checked;
    el("demoMode").hidden = !forced;
    el("modeLabel").hidden = forced;
    const label = forced ? "离线演示" : el("modeLabel").textContent;
    updateApiDot();
    syncOfflineWarning();
    el("sideModel").textContent = label === "自动选择" ? "" : label.replace("离线确定性模式","离线").replace("本机 CLI 已配置的模型", "本机 CLI");
    el("memoryToggle").setAttribute("aria-checked", String(el("memoryOnlySoftware").checked));
  }
  function chips() {
    if (!initialized) return;
    const container = el("attached");
    const total = files.size + measurements.length;
    container.replaceChildren();
    el("evidenceCount").textContent = total;
    el("evidenceCount").hidden = !total;
    const chip = (symbol, label, run) => {
      const entry = button(undefined, run, "chipButton");
      entry.title = label;
      entry.append(icon(symbol), node("span", label));
      container.append(entry);
    };
    if (repairs.label()) chip("chip", repairs.label(), () => panel(true, "repairs"));
    if (measurements.length) chip("gauge", measurements.length + " 条读数", () => readings(false));
    const limit = measurements.length ? 2 : 3;
    for (const [index, name] of Array.from(files.keys()).slice(0, limit).entries()) {
      chip(design.test(name) ? "chip" : /\.csv$/i.test(name) ? "wave" : "note", name, () => {
        panel(true, "files");
        const item = el("filesList").children[index];
        const options = item?.querySelector("details");
        if (options) options.open = true;
        item?.scrollIntoView({block:"nearest"});
        if (item) {
          item.classList.add("selectedFile");
          setTimeout(() => item.classList.remove("selectedFile"), 1300);
        }
      });
    }
    if (files.size > limit) chip("clip", "另 " + (files.size - limit) + " 份", () => panel(true, "files"));
    if (el("memoryOnlySoftware").checked) chip("lock", "仅内存", () => panel(true, "files"));
    if (!el("boardField").hidden) chip("folder", el("boardTarget").selectedOptions[0].text, () => panel(true, "files"));
    container.hidden = !container.childElementCount;
    for (const b of container.querySelectorAll("button")) b.disabled = busy;
    syncMode();
    resize();
  }
  function setScreen(name) {
    const canvas = el("canvas");
    for (const kind of ["landing", "prepared", "conversation"]) canvas.classList.toggle(kind, name === kind);
    el("roundLabel").hidden = el("exportMenu").hidden = !rounds;
    if (name === "landing") el("thread").scrollTop = 0;
    resize();
  }
  function anchor(target) {
    requestAnimationFrame(() => {
      const scroller = el("thread");
      if (!target?.isConnected) return;
      const top = target.getBoundingClientRect().top - scroller.getBoundingClientRect().top;
      scroller.scrollTop = Math.max(0, scroller.scrollTop + top - 24);
    });
  }
  function pending(text) {
    setScreen("conversation");
    closeMenus();
    el("pendingPrompt").textContent = text;
    el("pendingTurn").hidden = false;
    anchor(el("pendingTurn"));
  }
  function finish() {
    el("pendingTurn").hidden = true;
    setScreen(rounds ? "conversation" : demo ? "prepared" : "landing");
    if (rounds) anchor(el("history").lastElementChild);
    else if (demo) el("thread").scrollTop = 0;
    paint();
    chips();
  }
  function lock(value) {
    for (const item of document.querySelectorAll("#projectTree, #starterTree")) item.inert = value;
    for (const control of document.querySelectorAll("#createProject, #editSession, #projectSwitch, #openExamples, #tryDemo, #sidebarClient, #sidebarConfig, #openClient, #addReading, #openInspection, #openBlind, #attached button, #starterActions button, #attachMenu button")) {
      control.disabled = value;
    }
    el("analyze").hidden = !!activeReview;
    if (value) closeMenus();
    else syncMode();
  }
  function start() {
    initialized = true;
    selected = read("project", true);
    applyTheme(read("theme"));
    window.addEventListener("storage", event => {
      if (event.key === "board-desk-theme") applyTheme(event.newValue);
      if (event.key === "board-desk-projects") refresh();
    });
    el("themeToggle").onclick = () => {
      const theme = document.documentElement.dataset.theme === "light" ? "dark" : "light";
      applyTheme(theme);
      save("theme", theme);
    };
    el("studio").classList.toggle("navCollapsed", read("nav") === "closed");
    el("hideSidebar").onclick = () => sidebar(false);
    el("showSidebar").onclick = () => sidebar(true);
    el("scrim").onclick = () => el("studio").classList.contains("navOpen") ? sidebar(false) : panel(false);
    narrow.addEventListener("change", () => {
      el("studio").classList.remove("navOpen");
      syncOverlay();
    });
    compact.addEventListener("change", syncOverlay);
    window.addEventListener("resize", resize);
    syncOverlay();
    el("toggleEvidence").onclick = () => panel(el("evidenceDrawer").hidden);
    el("closeEvidence").onclick = () => panel(false);
    el("readingsTab").onclick = () => readings(false);
    el("repairTab").onclick = () => panel(true,"repairs");
    el("guideTab").onclick = () => guidance.open();
    el("filesTab").onclick = el("manageFiles").onclick = () => panel(true, "files");
    el("addReading").onclick = () => readings(true);
    el("pickFiles").onclick = () => el("files").click();
    el("pickFolder").onclick = () => el("folder").click();
    el("memoryToggle").onclick = () => {
      el("memoryOnlySoftware").checked = !el("memoryOnlySoftware").checked;
      chips();
    };
    el("memoryOnlySoftware").addEventListener("change", chips);
    el("demoOffline").addEventListener("change", syncMode);
    el("clientFromDrawer").onclick = () => el("openClient").click();
    el("sidebarClient").onclick = () => {
      closeNavigation();
      if (pairCode) panel(true, "files");
      else el("openClient").click();
    };
    el("sidebarConfig").onclick = () => {
      if (narrow.matches) sidebar(false);
      el("openConfig").click();
    };
    el("openExamples").onclick = el("tryDemo").onclick = () => {
      if (narrow.matches) sidebar(false);
      el("exampleDialog").showModal();
    };
    el("projectSwitch").onclick = switcher;
    el("editSession").onclick = () => organize("organize", sessionId);
    el("resetCase").onclick = () => newSession();
    el("openHistory").onclick = openSearch;
    el("closeHistory").onclick = () => el("historyDialog").close();
    el("historyQuery").oninput = search;
    el("createProject").onclick = el("switchCreate").onclick = () => {
      el("switchDialog").close();
      organize("create");
    };
    el("organizeForm").onsubmit = event => { event.preventDefault(); saveOrganization(editAction); };
    el("dissolveProject").onclick = () => saveOrganization("dissolve");
    for (const b of document.querySelectorAll("[data-close]")) b.onclick = () => b.closest("dialog").close();
    for (const d of document.querySelectorAll(".popup")) {
      d.addEventListener("toggle", () => { if (d.open) closeMenus(d); });
      d.querySelector(".menu").addEventListener("click", e => {
        if (e.target.closest("button")) d.open = false;
      });
    }
    document.addEventListener("click", event => closeMenus(event.target.closest(".popup")));
    document.addEventListener("keydown", event => {
      if (event.isComposing || document.querySelector("dialog[open]")) return;
      if (event.key === "Escape") {
        const popup = document.querySelector(".popup[open]");
        if (popup) {
          popup.open = false;
          popup.querySelector("summary").focus();
        } else if (el("studio").classList.contains("navOpen")) sidebar(false);
        else if (!el("evidenceDrawer").hidden) panel(false);
      }
      if (busy || receiving || event.altKey) return;
      if ((event.metaKey || event.ctrlKey) && ["k","i"].includes(event.key.toLowerCase())) {
        event.preventDefault();
        if (event.key.toLowerCase() === "k") openSearch();
        else newSession();
      }
      if (event.key === "Enter" && !event.shiftKey && !event.repeat) {
        if (event.target === description) {
          event.preventDefault();
          el("form").requestSubmit();
        } else if (event.target.matches("#readingPanel input")) {
          event.preventDefault();
          el("addMeasurement").click();
        } else if (event.target.matches("#filePanel input")) {
          event.preventDefault();
        }
      }
    });
    let depth = 0;
    function stopDrag() { depth = 0; el("dropMask").hidden = true; }
    window.addEventListener("dragenter", event => {
      if (busy || !event.dataTransfer?.types.includes("Files") || document.querySelector("dialog[open]")) return;
      depth++;
      el("dropMask").hidden = false;
    });
    window.addEventListener("dragleave", () => { if (--depth <= 0) stopDrag(); });
    window.addEventListener("dragend", stopDrag);
    window.addEventListener("drop", event => {
      stopDrag();
      if (busy || event.target.closest("#dropZone") || document.querySelector("dialog[open]")) return;
      if (event.dataTransfer?.files.length) addFiles(Array.from(event.dataTransfer.files));
    });
    new MutationObserver(syncMode).observe(el("modeLabel"), {childList:true, subtree:true});
    paint();
    refresh();
    chips();
  }
  return {start, saved, dirty, allowSwitch, suggestFolder, useFolder, resize, sample, panel, readings, paint, refresh, chips, finish, pending, completed,
    lock, setScreen, icon, clearProject: () => project(""), inOverlay: () => compact.matches};
})();
