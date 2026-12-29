/* Local draft review. This script only presents the manifest. The server rebuilds the
 * provider's evidence store and owns the actual policy (including tools and retries). */
const inspectionDesk = (() => {
  const names = {
    description: "本轮描述", history: "历史描述", design: "EDA 工程", wave: "采集波形",
    software: "固件和符号", runtime: "日志及文本", visual: "图片和文档",
    measurements: "实测与复测", repairs: "实物板改动",
  };
  const titles = keys => keys.map(k => names[k] || k).join("、") || "无";

  function destination(payload) {
    const cfg = payload.provider_config || {};
    if (payload.mode === "offline") return "离线计算";
    if (payload.mode === "auto") return "自动选择 · 依次尝试已配置的 dsh、兼容 API、Gemini";
    if (payload.mode === "openai_compat") {
      let host = "已配置的兼容 API";
      try { host = new URL(cfg.base).host || host; } catch (_) { /* Server default. */ }
      return [host, cfg.model].filter(Boolean).join(" · ");
    }
    if (payload.mode === "gemini") return ["Gemini", cfg.model].filter(Boolean).join(" · ");
    return payload.mode === "claude_cli" ? "Claude CLI · 文本" : "dsh";
  }

  function problem(issue, fix) {
    const row = node("div", undefined, "inspectProblem " + issue.level);
    const label = node("div", undefined, "inspectNote");
    if (issue.id) label.append(node("code", issue.id));
    label.append(node("strong", issue.text));
    row.append(label, node("p", issue.next));
    if (fix) {
      const link = {wave:"核对采集", readings:"查看读数", board:"选择板号", scope:"核对范围", files:"查看附件"};
      row.append(button(link[issue.action] + " →", () => fix(issue), "inspectLink"));
    }
    return row;
  }

  function health(plan, fix) {
    const pane = el("inspectionHealth"), q = plan.quality;
    const heading = node("div", undefined, "labRow");
    heading.append(node("h3", "材料检查"), node("span", plan.source === "synthetic" ? "模拟数据" : "本机解析", "labTag"));
    const numbers = node("div", undefined, "labMeters");
    for (const [n, title] of [[q.waves,"可复算波形"],[q.measurements,"有效实测"],[q.review,"待核对"]]) {
      const block = node("div");
      block.append(node("b", String(n)), node("small", title));
      if (n && title === "待核对") block.className = "attention";
      numbers.append(block);
    }
    pane.replaceChildren(heading, numbers);
    if (!q.issues.length) {
      const ok = node("div", undefined, "inspectClear");
      ok.append(studio.icon("shield"), node("strong", "未发现需要补正的项目"));
      pane.append(ok, node("p", "这里只核对材料是否可用。板件是否正常，还需结合诊断和复测。", "labFine"));
    }
    for (const issue of q.issues) pane.append(problem(issue, fix));
    const more = plan.warnings.filter(w => !w.includes("source=synthetic"));
    if (more.length) {
      const extra = node("details", undefined, "inspectExtra");
      extra.append(node("summary", "解析提示 · " + more.length));
      for (const w of more) extra.append(node("p", w));
      pane.append(extra);
    }
  }

  function openSource(issue, rows) {
    if (issue.action === "readings") return studio.readings(true);
    studio.panel(true, "files");
    const item = rows.find(r => r.id === issue.id);
    if (issue.action === "board") return el("boardTarget").focus();
    if (!item) return;
    const details = el("csv-" + item.sha256) || el("csv-" + item.name);
    if (!details) return;
    details.open = true;
    const setup = details.closest("li")?.querySelector(issue.key === "sync" ? ".syncSetup" : ".captureSetup");
    const target = setup && ["setup", "rate", "factor", "plateau", "sync"].includes(issue.key) ? setup : details;
    target.open = true;
    requestAnimationFrame(() => {
      target.scrollIntoView({block:"center"});
      target.querySelector("summary")?.focus({preventScroll:true});
    });
  }

  function evidenceRow(row, model) {
    const item = node("div", undefined, "scopeFile");
    const labels = node("div");
    const extra = [row.storage, row.stale ? "已失效 · 不提供给模型" : "",
      row.thumbnail && model ? (row.initial_image ? "首轮可附图" : "仅后续图像工具") : ""].filter(Boolean).join(" · ");
    labels.append(node("code", row.id), node("span", row.name), node("small", extra));
    item.append(labels);
    if (row.thumbnail) {
      const preview = node("img");
      preview.alt = row.id + " · " + row.name;
      preview.src = "data:image/jpeg;base64," + row.thumbnail;
      item.append(preview);
    }
    if (row.preview) item.append(node("p", row.preview));
    return item;
  }

  async function errorPanel(message) {
    const dialog = el("inspectionDialog"), pane = el("inspectionHealth"), scope = el("inspectionScope");
    const fields = /读数|实测|复测|测点.*单位/.test(message);
    el("inspectionSub").textContent = "材料未通过检查 · 未调用模型";
    pane.replaceChildren(node("h3", "请先核对输入"), node("p", message, "error"));
    scope.replaceChildren(node("h3", fields ? "检查读数" : "检查附件"));
    let guidance = "保留原始文件，核对提示中的文件名与格式。可以先移除该文件，单独检查其他证据。";
    if (/递增|时间列/.test(message)) guidance = "检查时间列的重复值、倒序或多次触发拼接。请按每次采集分别导出，保留原始顺序。";
    else if (/列数|表头|CSV/.test(message)) guidance = "检查表头、通道名、单位行和缺失值。请勿用零替代未知采样值。";
    else if (fields) guidance = "核对单位、数值、参考范围和复测条件。";
    scope.append(node("p", guidance));
    const local = el("inspectionOffline"), confirm = el("inspectionConfirm");
    local.hidden = true;
    el("inspectionCount").textContent = "草稿和附件仍在";
    confirm.textContent = fields ? "查看读数" : "查看附件";
    let decision = null;
    confirm.onclick = () => {
      decision = {fix:{action:fields ? "readings" : "files"},rows:[]};
      dialog.close();
    };
    const closed = new Promise(resolve => dialog.addEventListener("close", resolve, {once:true}));
    dialog.showModal();
    await closed;
    pane.replaceChildren();
    scope.replaceChildren();
    confirm.onclick = null;
    return decision;
  }

  async function inspect(payload, signal) {
    // No API tokens or provider request on the preview route.
    let plan;
    try {
      plan = await post("/api/review/preview", {...payload, provider_config:{}}, signal);
    } catch (err) {
      if (signal.aborted || err.name === "TypeError" || err.name === "SyntaxError") throw err;
      return errorPanel(err.message);
    }
    signal.throwIfAborted();
    const dialog = el("inspectionDialog"), panel = el("inspectionScope");
    const online = payload.mode !== "offline";
    const confirm = el("inspectionConfirm"), local = el("inspectionOffline");
    const groupRows = plan.groups.map(g => ({...g, rows:plan.rows.filter(r => r.category === g.key)}))
      .filter(g => g.rows.length);
    const checks = new Map(), selected = new Set(plan.selected);
    let decision = null;
    const answer = localOnly => {
      decision = {local_only:localOnly, preview_digest:plan.digest, model_scope:[...selected]};
      dialog.close();
    };
    function update() {
      let count = 0;
      for (const [key, input] of checks) {
        input.checked = !input.disabled && selected.has(key);
        input.closest(".scopeGroup").classList.toggle("allowed", input.checked);
        if (input.checked) count++;
      }
      const useModel = online && count > 0;
      local.hidden = !useModel;
      confirm.textContent = useModel ? "确认范围并分析" : "仅本机分析";
      confirm.onclick = () => answer(!useModel);
      el("inspectionCount").textContent = useModel
        ? "允许模型读取 " + count + " / " + checks.size + " 类"
        : "本轮不调用模型";
    }
    function preset(keys) {
      selected.clear();
      for (const k of keys) selected.add(k);
      update();
    }
    el("inspectionSub").textContent = "第 " + plan.round + " 轮 · " + destination(payload);
    health(plan, issue => {
      if (issue.action === "scope") {
        panel.scrollIntoView({block:"start"});
        panel.querySelector("button")?.focus();
        return;
      }
      decision = {fix:issue, rows:plan.rows};
      dialog.close();
    });
    const head = node("div", undefined, "labRow");
    head.append(node("h3", online ? "模型可见范围" : "本机材料清单"));
    if (online) {
      const presets = node("div", undefined, "scopeActions");
      presets.append(button("全部", () => preset(plan.groups.map(g => g.key))),
        button("仅描述", () => preset(["description"])), button("全不选", () => preset([])));
      head.append(presets);
    } else head.append(node("span", "仅本机", "labTag"));
    panel.replaceChildren(head, node("p", online
      ? "勾选后，模型可读取该类文件名、摘要和工具查询结果。范围也适用于重试，并沿用到下轮。"
      : "本轮仅在这台电脑上计算。展开各类材料，可查看来源和原件保存方式。", "labFine"));
    if (online && plan.memory_only_software) {
      panel.append(node("p", "软件原件仅内存读取。若需禁止模型读取，请取消下方的固件和日志选项。", "privacyAlert"));
    }
    if (online && plan.image_count) panel.append(node("p", payload.mode === "claude_cli"
      ? "本机 CLI 不支持传图。可取消图片和文档，保留其他材料供模型分析。"
      : "允许图片时，首轮最多随附 " + plan.initial_image_limit + " 张图像，模型也能请求局部图。", "labFine"));
    for (const g of groupRows) {
      const card = node("div", undefined, "scopeGroup");
      const top = node("div", undefined, "scopeTop");
      const label = node("label");
      if (online && g.present) {
        const input = document.createElement("input");
        input.type = "checkbox";
        input.value = g.key;
        input.setAttribute("aria-label", "允许模型读取" + g.title);
        input.onchange = () => {
          if (input.checked) selected.add(g.key);
          else selected.delete(g.key);
          update();
        };
        checks.set(g.key, input);
        label.append(input);
      }
      label.append(node("strong", g.title), node("small", "· " + g.rows.length));
      const content = node("div", undefined, "scopeRows");
      content.id = "scopeRows-" + g.key;
      content.hidden = g.key !== "description" && !g.rows.some(r => r.stale);
      const expand = button("", () => { content.hidden = !content.hidden; sync(); }, "scopeExpand");
      function sync() {
        expand.textContent = content.hidden ? "查看" : "收起";
        expand.setAttribute("aria-expanded", String(!content.hidden));
        expand.setAttribute("aria-label", expand.textContent + g.title);
      }
      expand.setAttribute("aria-controls", content.id);
      sync();
      top.append(label, expand);
      for (const r of g.rows) content.append(evidenceRow(r, online && payload.mode !== "claude_cli"));
      card.append(top, node("p", g.detail, "scopeDescription"), content);
      panel.append(card);
    }
    if (online) panel.append(node("p", "仅本机的材料仍参与本机判断。请核对描述、读数备注和已勾选材料是否重复包含敏感信息。", "labFine"));
    local.onclick = () => answer(true);
    update();
    const closed = new Promise(resolve => dialog.addEventListener("close", resolve, {once:true}));
    dialog.showModal();
    for (const target of [panel, el("inspectionHealth"), el("inspectionContent")]) target.scrollTop = 0;
    el("inspectionBack").focus({preventScroll:true});
    await closed;
    panel.replaceChildren();
    el("inspectionHealth").replaceChildren();
    confirm.onclick = local.onclick = null;
    return decision;
  }

  function receipt(audit, engine) {
    const {scope, quality, second_opinion:opinion} = audit;
    const box = node("details", undefined, "inspectReceipt");
    const status = !scope.permitted.length ? "仅本机" : engine === "offline" ? "模型尝试后回退" :
      scope.limited ? "模型限读" : "允许全部类别";
    const title = node("summary");
    title.append(studio.icon("shield"), node("span", "证据体检"),
      node("small", quality.review ? quality.review + " 项待核对" : "已检查", quality.review ? "attention" : ""),
      node("small", status, "inspectMode"));
    box.append(title);
    if (opinion) {
      box.append(node("strong", "限定范围内的模型意见"), node("p", opinion.summary));
      for (const step of opinion.checks) box.append(node("p", "· " + step));
    }
    if (scope.limited) box.append(node("p", "主结论由本机使用完整材料计算，模型意见仅供对照。", "labFine"));
    box.append(node("p", "允许模型读取 · " + titles(scope.permitted)), node("p", "仅本机 · " + titles(scope.local)));
    if (scope.permitted_ids.length) box.append(node("p", "许可清单 · " + scope.permitted_ids.join("、") +
      "。此清单记录可读取范围，不代表模型实际读取了每一项。", "labFine"));
    for (const issue of quality.issues) box.append(problem(issue));
    return box;
  }
  return {inspect, receipt, openSource};
})();
