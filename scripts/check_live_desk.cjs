"use strict";
// Explicitly opt in to the public 555 fixture only. No project is opened, created or saved.
// Pass the session ID of the already-open test copy via BOARD_TEST_EDA_WINDOW.
// BOARD_TEST_ONLINE_MODEL=claude_cli also sends text evidence to the configured provider.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const run = require("./check_desk.cjs");

async function verify(page, url) {
  const windowId = process.env.BOARD_TEST_EDA_WINDOW;
  const online = process.env.BOARD_TEST_ONLINE_MODEL === "claude_cli";
  const target = process.env.BOARD_TEST_OUTPUT;
  assert(windowId, "Set BOARD_TEST_EDA_WINDOW to the public 555 example session ID");
  const errors = [];
  page.on("pageerror", e => errors.push(String(e)));
  page.setDefaultTimeout(45000);
  const byId = name => page.locator("#" + name);
  const save = async name => {
    if (target) await page.screenshot({path: path.join(target, name + ".png")});
  };
  const download = async selector => {
    await page.locator("#exportMenu summary").click();
    const [file] = await Promise.all([page.waitForEvent("download"), byId(selector).click()]);
    return fs.readFileSync(await file.path(), "utf8");
  };
  await page.goto(url);
  await byId("openClient").click();
  await page.locator("#clientWindow:enabled").waitFor();
  const choice = await byId("clientWindow").locator("option").evaluateAll(
    (opts, id) => opts.find(o => o.value === id)?.text, windowId);
  assert.match(choice || "", /typec_555_breath_led\.eprj3/i, "Only use an isolated 555 example copy");
  await byId("clientWindow").selectOption(windowId);
  await byId("clientDemo").check();
  await save("client");
  await byId("syncClient").click();
  await page.waitForFunction(() => !document.querySelector("#clientDialog").open
    || document.querySelector("#clientStatus").classList.contains("error"), null, {timeout:150000});
  assert(!(await byId("clientDialog").isVisible()), await byId("clientStatus").innerText());
  if (!(await byId("filePanel").isVisible())) await byId("toggleEvidence").click();
  assert.match(await byId("pairStatus").innerText(),/已同步 2 个图页/);
  assert.equal(await page.locator("#filesList li").count(), 2);
  console.log("Native schematic and PCB received.");
  await byId("description").fill("模拟案例 · 555 呼吸灯板上电后 D2 不亮。供电尚未实测，请用工程一致性检查核对 D2、R4 的连接和原理图与 PCB 差异，选一个相关位号供原理图和 PCB 定位，给出区分原因的检查建议。");
  await byId("openConfig").click();
  await byId("mode").selectOption(online ? "claude_cli" : "offline");
  if (online) {
    await byId("testConfig").click();
    await page.locator("#testConfig:enabled").waitFor({timeout:180000});
    assert.match(await byId("configStatus").innerText(), /连通正常/);
    assert.match(await byId("apiDot").getAttribute("class"), /\bonline\b/);
    await save("provider");
    console.log("Model ping passed.");
  }
  await page.locator("#configForm button[type=submit]").click();
  await byId("analyze").click();
  if (online) await byId("inspectionConfirm").click();
  await page.locator("#analyze:enabled").waitFor({timeout:480000});
  await page.locator(".reportHero").first().waitFor();
  await save("review");
  const result = JSON.parse(await download("saveJson"));
  if (target) {
    fs.writeFileSync(path.join(target, "live-report.md"), await download("saveMd"));
    fs.writeFileSync(path.join(target, "live-result.json"), JSON.stringify(result,null,2));
  }
  assert.equal(result.source,"synthetic");
  assert.equal(result.board_options.length,1);
  assert.equal(result.report.conclusion_status, "hypothesis");
  assert.equal(result.engine, online ? "agent_loop" : "offline");
  if (online) {
    assert.equal(result.report.model_trace.provider,"claude_cli");
    assert.notEqual(result.report.model_trace.model, "unknown");
    assert.equal(await byId("modeLabel").innerText(), result.report.model_trace.model);
    assert(result.report.out_of_scope_notes.some(note => note.includes("跳过地网")));
    assert(result.markdown.includes("本机预检"));
    if (result.trace.some(step => step.provider === "claude_cli")) {
      assert(result.markdown.includes("模型请求"));
    }
    assert.match(result.report.summary + JSON.stringify(result.report.hypotheses), /D2|BREATH_LED_A/);
    assert(result.report.hypotheses.some(h => h.evidence.some(id => id !== "E0")));
  }
  const locate = page.locator(".edaLocateBtn").first();
  assert(await locate.count(), "A hardware finding must have a location");
  await locate.evaluate(button => {
    for (let e=button.parentElement; e; e=e.parentElement) if (e.tagName==="DETAILS") e.open=true;
  });
  await locate.click();
  await page.locator(".edaLocateBtn:enabled").first().waitFor();
  await page.waitForFunction(() => document.querySelector(".edaLocateBtn")?.nextElementSibling?.textContent?.includes("EDA 已确认选中"), null, {timeout:47000});
  await locate.evaluate(button => button.scrollIntoView({block:"center"}));
  await save("selected");
  console.log("Verified " + result.engine + " / " + result.report.model_trace.model + " and a positive editor selection receipt.");
  if (!online && result.report.checks[0].id.startsWith("check_unrouted_")) {
    const expected = result.report.checks[0].id.slice("check_unrouted_".length);
    await page.locator(".startGuide").first().click();
    const linked = page.locator(".guideLocate").filter({hasText:expected}).first();
    await linked.click();
    const feedback = page.locator(".guideLocations").getByText("EDA 已确认选中 " + expected, {exact:false});
    await feedback.waitFor({timeout:60000});
    await save("guide-selected");
    await page.locator(".guidedAction").click();
    assert.equal(await byId("measurementPoint").inputValue(), expected);
    assert.equal(await byId("measurementMetric").inputValue(), "continuity");
    await byId("continuityValue").selectOption("开路");
    assert.match(await byId("liveReading").innerText(), /支持开路假设/);
    await byId("continuityValue").selectOption("导通");
    assert.match(await byId("liveReading").innerText(), /已导通/);
    await byId("continuityValue").selectOption("");
    await byId("filesTab").click();
    console.log("Guided navigation received a positive client receipt. Both synthetic continuity branches passed.");
  }
  if (online || await page.locator(".edaTarget").count()) {
    const target = page.locator(".edaTarget").first();
    assert(await target.count(), "Expected a designator resolvable on both sheets");
    const card = target.locator("..");
    const button = card.locator(".edaLocateBtn");
    const feedback = card.locator(".edaLocateBtn + small");
    await target.evaluate(e => {
      for (let n=e; n; n=n.parentElement) if (n.tagName==="DETAILS") n.open=true;
    });
    for (const [domain, label] of [["SCH","原理图"], ["PCB","PCB"]]) {
      await target.selectOption(domain);
      await button.click();
      await feedback.filter({hasText: "EDA 已确认选中 " + label}).waitFor({timeout:60000});
      assert((await feedback.innerText()).includes("EDA 已确认选中 " + label), await feedback.innerText());
      await button.evaluate(e => e.scrollIntoView({block:"center"}));
      await save("selected-" + domain);
      console.log((await feedback.innerText()).slice(0, 70));
    }
  }
  for (const width of [360,768,1366]) {
    await page.setViewportSize({width,height:850});
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth+1));
  }
  const disconnected = page.waitForResponse(response => response.url().endsWith("/api/client/disconnect"));
  await byId("disconnectClient").click();
  assert((await disconnected).ok());
  assert.match(await byId("pairStatus").innerText(), /已断开直连/);
  assert.deepEqual(errors, []);
}
run(verify).catch(e => {console.error(e);process.exitCode=1;});
