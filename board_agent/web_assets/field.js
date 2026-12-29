"use strict";

/* Checklist ticks live outside the diagnostic evidence. Their presence can never
   confirm a fault. A linked measurement is independently tracked by round and ID. */
const fieldDesk = (() => {
  let marks = {};
  const refreshers = new WeakMap();
  function reset(state = {}) {
    marks = state.checklist_marks || {};
  }
  function marked(round, key) {
    return marks[round]?.includes(key) || false;
  }
  function refresh() {
    for (const list of document.querySelectorAll("#history .checks")) refreshers.get(list)?.();
  }
  function bind(section, list, round, items, title, fill) {
    const rows = [...list.children].map((li, i) => {
      const input = li.querySelector("input[type=checkbox]"), key = items[i].id;
      const label = node("small", "", "taskState");
      li.querySelector(".row").after(label);
      input.onchange = async () => {
        const checked = input.checked, sid = sessionId;
        input.dataset.pending = String(checked);
        paint();
        try {
          const res = await fetch("/api/field/check", {
            method: "POST", headers: {"Content-Type":"application/json"}, keepalive: true,
            body: JSON.stringify({session_id:sid, round, check_id:key, checked})
          });
          if (!res.ok) throw Error((await res.json()).error || "保存失败");
          if (sessionId !== sid || !input.isConnected) return;
          const values = new Set(marks[round] || []);
          if (checked) values.add(key); else values.delete(key);
          marks[round] = [...values];
        } catch (err) {
          if (input.isConnected) status("手动进度未保存 · " + err.message, true);
        } finally {
          delete input.dataset.pending;
          if (input.isConnected) paint();
        }
      };
      return {key, input, label};
    });
    function paint() {
      let done = 0;
      for (const {key, input, label} of rows) {
        const associated = measurements.filter(m => m.check_round === round && m.check_id === key);
        const reading = associated.filter(m => !m.stale_reason).at(-1);
        const saving = input.dataset.pending !== undefined;
        input.checked = !!reading || (saving ? input.dataset.pending === "true" : marked(round, key));
        input.disabled = !!reading || saving;
        label.textContent = saving ? "正在保存…" : reading ? (reading.id ? "关联读数 " + reading.id : "已填读数 · 待提交")
          : input.checked ? "手动标记 · 未关联读数"
          : associated.length ? "先前的关联读数已失效" : "";
        label.hidden = !label.textContent;
        if (input.checked) done++;
      }
      if (!el("guidePanel").hidden && section.isConnected) guidance.render();
      title.textContent = "下一步检查 · 已完成 " + done + " / " + rows.length;
      fill.style.width = (rows.length ? Math.round(done / rows.length * 100) : 0) + "%";
    }
    refreshers.set(section, paint);
    paint();
  }
  async function getCapture(record, signal) {
    const res = await fetch("/api/field/capture", {
      method:"POST", headers:{"Content-Type":"application/json"}, signal,
      body:JSON.stringify({session_id:record.session_id, round:record.round, sha256:record.sha256})
    });
    if (!res.ok) throw Error((await res.json()).error || "取回波形失败");
    return res.blob();
  }
  function previewFile(entry) {
    if (entry.file) return Promise.resolve(entry.file);
    if (!entry.retained) return Promise.reject(Error("本机没有保留这份波形。"));
    return entry.previewLoad ||= getCapture(entry.retained).catch(err => {
      delete entry.previewLoad;
      throw err;
    });
  }

  // Determine the next operation from the rule before considering generic text.
  // Unstructured model output may suggest a measurement but is never executable.
  function action(check) {
    const id = check.id || "", text = check.instruction || "";
    if (/^(check_ripple_control|repeat_scope)$/.test(id) || /波形设置|两组仪器条件/.test(text))
      return {kind:"setup", label:"设置波形条件"};
    if (id.startsWith("check_unrouted_") && /两个焊盘.*通断/.test(text)) {
      const net = id.slice("check_unrouted_".length);
      if (net && net.length <= 120 && text.includes(net))
        return {metric:"continuity", point:net, rule:"twoPads", label:"记录焊盘通断"};
    }
    if (/^check_hw_brownout/.test(id))
      return {metric:"current", point:"VIN", label:"记录输入电流"};
    if (id === "compare_en") return {metric:"voltage", point:"EN", label:"复测 EN"};
    if (id.startsWith("physical_")) return {metric:/通断/.test(text) ? "continuity" : "other",
      point:check.point || "", label:"核对实物状态"};
    if (id === "measure_en") return {metric:"voltage", point:"EN"};
    if (id === "check_receiver") return {metric:"uart_config", point:"RX"};
    if (id === "check_receiver_retest") return {metric:"uart_rx", point:"RX", retest:true};
    if (id === "verify_uart_reception") return {metric:"other", point:"RX", label:"记录误码情况"};
    if (/^verify_fw_i2c_address_shift/.test(id))
      return {metric:"other", point:"I2C", label:"记录应答结果"};
    if (/^verify_fw_watchdog/.test(id))
      return {metric:"other", point:"NRST", label:"记录复位与启动"};
    if (/^check_i2c_nack/.test(id)) return {metric:"other", point:"I2C", label:"记录扫描结果"};
    if (/^verify_fw_clock_tree/.test(id)) return {metric:"other", point:"TX", label:"记录位宽"};
    if (/^verify_fw_rs485/.test(id)) return {metric:"other", point:"TX / DE", label:"记录时序"};
    if (/^check_i2c_samplerate/.test(id)) return {metric:"other", point:"I2C", label:"记录上升时间"};
    if (id.startsWith("check_fw_")) {
      const rules = {i2c_address_shift:"I2C", clock_tree_scale_mismatch:"RCC",
        watchdog_reset_loop:"RESET", spi_mode_cs_timing:"SPI", rs485_de_timing:"RS485"};
      const rule = Object.keys(rules).find(k => id.startsWith("check_fw_" + k + "_"));
      return rule ? {metric:"sw_retest", point:check.target || rules[rule], retest:true}
        : {metric:"other", point:check.target || "", label:"记录核对结果"};
    }
    const metric = /通断|导通/.test(text) ? "continuity" : /阻值|电阻/.test(text) ? "resistance"
      : /测量.*电流|电流读数/.test(text) ? "current" : /接收字节|接收数据/.test(text) ? "uart_rx"
      : /电压|电平|电源轨/.test(text) ? "voltage" : "other";
    return {metric, point:checkPoint(check)};
  }
  async function setup(check, evidence) {
    studio.panel(true, "files");
    const cited = new Set(evidence.filter(e => e.kind === "csv" && check.evidence?.includes(e.id)).map(e => e.sha256));
    const selected = [...files.values()].filter(entry =>
      (!cited.size || cited.has(entry.sha)) && el("csv-" + entry.sha));
    await Promise.allSettled(selected.map(entry => entry.preview?.ready));
    const panels = selected.map(entry => el("csv-" + entry.sha)).filter(Boolean);
    if (!panels.length) return status("请在附件中添加对应的波形 CSV，再设置仪器条件。", true);
    for (const panel of panels) {
      panel.open = true;
      const conditions = panel.querySelector(".captureSetup");
      if (conditions) conditions.open = true;
    }
    const first = panels[0].querySelector(".captureSetup") || panels[0];
    first.scrollIntoView({block:"center"});
    first.querySelector("input,select")?.focus({preventScroll:true});
  }
  return {reset, bind, refresh, getCapture, previewFile, action, setup};
})();
