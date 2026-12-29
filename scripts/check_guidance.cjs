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
  await click(".startGuide");
  assert.match(await $(".guideLocate").first().textContent(),/EN/);
  await click(".guidedAction");
  assert.equal(await $("#measurementPoint").inputValue(),"EN");
  await $("#measurementValue").fill("0.6");
  await click("#referenceRange summary");
  await $("#refLow").fill("2");
  await $("#refHigh").fill("1.8");
  await click("#addMeasurement");
  assert.match(await $("#measurementError").textContent(),/上下限/);
  await $("#refHigh").fill("3.3");
  assert.match(await $("#liveReading").textContent(),/低于下限/);
  await $("#measurementUnit").selectOption("mV");
  assert.equal(await $("#refLow").inputValue(),"");
  await $("#measurementUnit").selectOption("V");
  await $("#refLow").fill("2");
  await $("#refHigh").fill("3.3");
  await click("#addMeasurement");
  assert.match(await $("#guidePanel").innerText(),/低于下限/);
  await snapshot("range");
  await click("#closeEvidence");
  await send(2);
  await page.reload({waitUntil:"networkidle"});
  await ready();
  await $(".round summary").first().click();
  await $(".startGuide").first().click();
  assert.match(await $("#guidePanel").innerText(),/低于下限/);
  await click("#closeEvidence");
  await click("#resetCase");
  await demo("B");
  await click(".startGuide");
  await click(".guidedAction");
  await $("#receiverBaud").fill("115200");
  assert.match(await $("#liveReading").innerText(),/9615 baud/);
  await click("#addMeasurement");
  await $("#guidePanel .yes.suggested").waitFor();
  await snapshot("uart");
  await click("#closeEvidence");
  await click("#resetCase");
  await demo("D");
  await click(".startGuide");
  await click(".guidedAction");
  await $("#measurementNote").fill("扫描无响应");
  await $("#checkAnswer").selectOption("no");
  await click("#addMeasurement");
  await $("#guidePanel .no.suggested").waitFor();
  await click("#closeEvidence");
  await click("#resetCase");
  await demo("F2");
  await click(".startGuide");
  await click(".guidedAction");
  assert.equal(await $("#measurementMetric").inputValue(),"sw_retest");
  assert.deepEqual(errors,[]);
  console.log("Guided voltage limits, persistence, UART, I²C and controlled retest passed.");
  } catch (error) {
    await snapshot("failure");
    throw error;
  }
}
run(verify).catch(e => {console.error(e); process.exitCode=1;});
