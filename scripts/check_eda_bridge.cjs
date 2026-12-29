"use strict";
// Browser end-to-end test with the actual plugin JavaScript and a simulated EDA host.
// The host is deliberately limited to read-only document, navigation and selection APIs.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

module.exports = async ({page, url, go}) => {
  let poll, code, found = true, revision = 1;
  const requests = [], messages = [], selected = [];
  const doc = {uuid: "pcb100", documentType: 3, name: "供电板"};
  function row(type, item, id) {
    return JSON.stringify({type, id}) + "||" + JSON.stringify(item) + "|\n";
  }
  const eda = {
    sys_Dialog: {showInputDialog: (...args) => args.at(-1)(code),
      showInformationMessage: message => { throw Error(message); }},
    sys_Message: {showToastMessage: message => messages.push(message)},
    sys_ClientUrl: {request: async (address, method, body, config) => {
      const route = new URL(address);
      assert.equal(route.origin, "http://127.0.0.1:8765");
      assert.equal(method, "POST");
      requests.push(route.pathname);
      return fetch(url + route.pathname, {method, ...config, body});
    }},
    dmt_Project: {getCurrentProjectInfo: async () => ({uuid: "prj1", name: "本机测试", data: []})},
    dmt_Pcb: {getAllPcbsInfo: async () => [{...doc, parentBoardName: "B1"}]},
    dmt_Schematic: {getAllSchematicPagesInfo: async () => []},
    dmt_SelectControl: {getCurrentDocumentInfo: async () => doc},
    dmt_EditorControl: {
      openDocument: async uid => { assert.equal(uid, doc.uuid); return "tab"; },
      activateDocument: async () => {}, waitForDocumentReady: async () => {},
      zoomToSelectedPrimitives: async () => { assert(found); }
    },
    sys_FileManager: {getDocumentSource: async () => (
      row("DOCHEAD", {docType: "PCB", uuid: doc.uuid, unit: "mil"}, "1") +
      row("LINE", {netName: "EN", startX: 0, startY: 0, endX: 3, endY: 4, width: 5 + revision, layerId: 1}, "trk")
    )},
    pcb_SelectControl: {
      clearSelected: async () => true,
      getAllSelectedPrimitives_PrimitiveId: async () => found ? ["trk"] : [],
      doCrossProbeSelect: async (_refs, _pins, nets) => {
        selected.push(Array.from(nets || []));
        return true; // Real clients may report success even when no primitive was selected.
      }
    }
  };
  const mock = {eda, setInterval: f => {poll = f; return 1;}, clearInterval: () => {}};
  const pluginPath = path.join(__dirname, "..", "eda_extension", "dist", "index.js");
  vm.runInNewContext(fs.readFileSync(pluginPath, "utf8"), mock, {filename: pluginPath, timeout: 5000});
  const plugin = mock.edaEsbuildExportName;
  if (!(await page.locator("#filePanel").isVisible())) await page.locator("#toggleEvidence").click();
  await page.locator("#pair").click();
  await page.locator("#pairCode").waitFor({state: "visible"});
  code = await page.locator("#pairCode").innerText();
  await plugin.connectDesk();
  const sync = async () => {
    const acked = page.waitForResponse(r => r.url().endsWith("/api/eda/ack") && r.ok());
    await plugin.sendPage();
    await acked;
    await page.locator("#analyze:enabled").waitFor();
  };
  await sync();
  await page.locator("#description").fill("VIN 有电压但无输出");
  await page.locator("#files").setInputFiles([{name: "rails.csv", mimeType: "text/csv",
    buffer: Buffer.from("time_ms,VIN_V,VOUT_V\n0,5,0.01\n1,5,0.03\n")}]);
  await page.locator("#filesList li").nth(1).waitFor();
  await go(null, 1);
  const select = async success => {
    found = success;
    const locate = page.locator(".edaLocateBtn").first();
    await locate.evaluate(element => {
      for (let parent = element.parentElement; parent; parent = parent.parentElement)
        if (parent.tagName === "DETAILS") parent.open = true;
    });
    await locate.click();
    await page.getByText("定位已排队", {exact: false}).first().waitFor();
    await poll();
    await page.getByText(success ? "EDA 已确认选中 EN" : "未能在图页中选中目标对象",
      {exact: false}).first().waitFor();
  };
  await select(true);
  await select(false);
  found = true;
  await page.locator(".startGuide").click();
  await page.locator(".guideLocate").first().click();
  await page.locator(".guideLocations").getByText("定位已排队", {exact:false}).waitFor();
  await poll();
  await page.locator(".guideLocations").getByText("EDA 已确认选中 EN", {exact:false}).waitFor();
  await page.locator("#closeEvidence").click();
  assert.deepEqual(selected, [["EN"], ["EN"], ["EN"]]);
  assert.equal(requests.filter(x => x === "/api/eda/locate-result").length, 3);
  revision++;
  await sync();
  await go(null, 2);
  assert.equal(await page.locator("#filesList li").count(), 2);
  assert.equal(requests.filter(x => x === "/api/eda/send").length, 2);
  console.log("EDA simulated host passed. Two sync batches, report and guided EN navigation, success and failure receipts.");
};
