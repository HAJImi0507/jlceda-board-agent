const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const run = require("./check_desk.cjs");

async function verify(page, url) {
  const $ = selector => page.locator(selector);
  const click = selector => $(selector).click();
  const out = process.env.BOARD_TEST_OUTPUT;
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(9000);
  const snapshot = async name => {
    if (!out) return;
    fs.mkdirSync(out, {recursive:true});
    await page.mouse.move(1, 1);
    await page.screenshot({path:path.join(out, name + ".png"), animations:"disabled"});
  };
  page.on("dialog", d => d.accept());
  await page.goto(url, {waitUntil:"networkidle"});
  try {
  const demo = async id => {
    await click("#openExamples");
    await click("#standbySample" + id);
    await click("#analyze:enabled");
    await ready();
  };
  const ready = async () => {
    await $(".round[open] .reportHero").waitFor();
    await $("#analyze:enabled").waitFor();
  };
  const send = async count => {
    await $("#description").fill("核对变更后的实测读数");
    await click("#analyze:enabled");
    await $(".round").nth(count-1).waitFor({state:"attached"});
    await ready();
  };
  await page.setViewportSize({width:1450,height:920});
  await demo("A");
  await $(".planRepair").first().click();
  await $("#specimenName").fill("模拟 Rev A · 01");
  await click("#createSpecimen");
  await $("#repairAfter").waitFor();
  assert((await $("#repairAfter").inputValue()).length > 5);
  await $("#repairKind").selectOption("replace");
  await $("#repairTarget").fill("R10");
  await $("#repairBefore").fill("100k");
  await $("#repairAfter").fill("10k");
  await click("#addPlan");
  await $(".applyRepair").waitFor();
  assert.match(await $("#attached").innerText(), /待分析/);
  await click(".applyRepair");
  await $("#boardCsv:enabled").waitFor();
  await snapshot("applied");
  await click("#closeEvidence");
  await click(".startGuide");
  await click(".guidedAction");
  await $("#measurementValue").fill("3.2");
  await click("#addMeasurement");
  await click("#closeEvidence");
  await send(2);
  await $(".physicalSnapshot").waitFor();
  assert.doesNotMatch(await $("#attached").innerText(), /待分析/);
  assert.match(await $(".physicalSnapshot").innerText(),/100k → 10k/);
  await click(".physicalSnapshot button");
  await $('.repairEntry select option[value="M1"]').waitFor({state:"attached"});
  await $(".repairEntry select").selectOption("M1");
  await click(".verifyRepair");
  await $(".repairEntry.verified").waitFor();
  await snapshot("verified");
  for (const [selector, needle] of [["#boardCsv","100k"],["#boardLog","复核依据"]]) {
    const [d] = await Promise.all([page.waitForEvent("download"), click(selector)]);
    assert(fs.readFileSync(await d.path(),"utf8").includes(needle));
  }
  await page.reload({waitUntil:"networkidle"});
  await ready();
  await $(".physicalSnapshot button").last().click();
  await $(".repairEntry.verified").waitFor();
  assert(await $("#specimen").isDisabled());
  await click(".undoRepair");
  await $(".repairEntry.undone").waitFor();
  await click("#readingsTab");
  assert.match(await $("#measurementList").innerText(),/已失效/);
  await click("#closeEvidence");
  await send(3);
  assert.match(await $(".physicalSnapshot").last().innerText(),/0 项生效/);
  await click("#resetCase");
  await click("#toggleEvidence");
  await click("#repairTab");
  await $("#specimen:enabled").waitFor();
  assert.equal(await $("#specimen option").count(),1);
  await click("#closeEvidence");
  await demo("A");
  await $(".planRepair").first().click();
  await $('#specimen option').nth(1).waitFor({state:"attached"});
  await $("#specimen").selectOption({index:1});
  await $(".repairEntry.undone").waitFor();
  await page.setViewportSize({width:390,height:844});
  await snapshot("mobile");
  assert.deepEqual(errors,[]);
  console.log("Board ledger, planning, verification, undo, exports, cross-session and demo isolation passed.");
  } catch (error) {
    await snapshot("failure");
    throw error;
  }
}
run(verify).catch(e => {console.error(e); process.exitCode=1;});
