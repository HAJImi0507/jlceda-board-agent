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
  const stage = async n => {
    await click(".nextDemo");
    await click("#analyze:enabled");
    await $(".round").nth(n-1).waitFor({state:"attached"});
    await ready();
  };
  const open = async () => {await click("#openComparison");await $("#compareResults").waitFor();};
  const close = () => click("#closeComparison");
  await demo("C");
  await open();
  assert.match(await $("#compareStatus").textContent(), /条件未补齐/);
  assert.equal(await $("#waveMetrics tbody tr").first().locator("td").last().textContent(),"—");
  await close();
  await stage(2);
  await open();
  assert.equal(await $("#waveMetrics tbody tr").first().locator("td").last().textContent(),"+60 mV");
  assert.match(await $("#cmpDifference").innerText(), /401 对样点.*30 mV/);
  assert(await $(".deltaZone").count() > 0);
  await $(".deltaZone").first().click();
  await click("#cmpReset");
  await click("#cmpClear");
  await snapshot("ripple");
  const {x,y,width:w} = await $("#waveCanvas").boundingBox();
  await page.mouse.click(x+w*.21,y+120);
  await page.mouse.click(x+w*.33,y+120);
  assert.match(await $("#cursorReadout").textContent(), /Δt/);
  await page.mouse.move(x+w*.15,y+130);
  await page.mouse.down();
  await page.mouse.move(x+w*.48,y+130,{steps:3});
  await page.mouse.up();
  await click("#cmpReset");
  await click("#cmpSplit");
  assert.equal(await $("#waveCanvas svg clipPath").count(),2);
  await click("#swapWaves");
  await $("#compareResults").waitFor();
  assert.equal(await $("#waveMetrics tbody tr").first().locator("td").last().textContent(),"-60 mV");
  await close();
  await click("#resetCase");
  await demo("D");await stage(2);await stage(3);
  await $(".round[open] .compareFromReport").last().click();
  await $("#compareResults").waitFor();
  await $("#comparePurpose").selectOption("repair");
  assert.match(await $("#cmpATrack option:checked").textContent(),/SDA/);
  assert.match(await $("#waveEvents").innerText(),/0x28 NACK[\s\S]*0x50 ACK/);
  await snapshot("i2c");
  await click("#waveEvents .eventAlert");
  assert.match(await $("#cursorReadout").textContent(), /Δt/);
  await $("#cmpAlign").selectOption("event");
  await $("#cmpOffset").fill("12");
  await $("#cmpOffset").press("Tab");
  for(const [selector,suffix,needle] of [["#saveComparison","md","0x28 NACK"],["#savePlot","svg","traceClip"]]){
    const [d]=await Promise.all([page.waitForEvent("download"),click(selector)]);
    if (out) await d.saveAs(path.join(out,"wave."+suffix));
    assert(fs.readFileSync(await d.path(),"utf8").includes(needle));
  }
  await $("#cmpBSession").selectOption({index:1});
  await $("#compareResults").waitFor();
  assert(await $("#cmpOverlay").isDisabled());
  assert.match(await $("#compareStatus").textContent(),/测点/);
  await click("#cmpBLink");
  await $(".round[open] .index[open]").waitFor();
  assert.match(await $(".round[open] .index").innerText(),/baseline/);
  await click("#resetCase");
  await demo("F2");
  await stage(2);
  await open();
  assert.match(await $("#compareStatus").textContent(),/采样/);
  assert.match(await $("#waveEvents").textContent(),/复位脉冲/);
  await click("#cmpSplit");
  await snapshot("reset");
  await page.setViewportSize({width:390,height:844});
  await $("#waveCanvas").scrollIntoViewIfNeeded();
  await snapshot("mobile");
  assert(await page.evaluate(() => document.querySelector("#compareDialog").scrollWidth <= window.innerWidth));
  await close();
  await page.setViewportSize({width:1450,height:920});
  await click("#resetCase");
  // Exceed the old 8 KiB JSON cap on transient files while staying inside upload limits.
  const wave = n=>({name:"angle"+n+".csv",mimeType:"text/csv",
    buffer:Buffer.from("time_ms,rail_V\n" + Array.from({length:2400},(_,i)=>i + "," + (i%5===3 ? n : i%5)).join("\n"))});
  assert(wave(2).buffer.length > 8192);
  await click("#openComparison");
  await $("#cmpPair").setInputFiles([wave(2),wave(3)]);
  await $("#compareResults").waitFor();
  assert.match(await $("#cmpASession option:checked").textContent(),/临时文件/);
  assert.equal(await $("#filesList li").count(),0);
  await close();
  await $("#files").setInputFiles([wave(2),wave(3)]);
  await $("#filesList li").nth(1).waitFor({state:"attached"});
  if (await $("#closeEvidence").isVisible()) await click("#closeEvidence");
  await open();
  assert.match(await $("#cmpANote").textContent(),/未提交/);
  assert.equal(await $(".round").count(),0);
  assert.deepEqual(errors,[]);
  console.log("Wave windows, units, cursors, split mode, 0x28/0x50 ACK, comparison reports, source links and transient input passed.");
  } catch (error) {
    await snapshot("failure");
    throw error;
  }
}
run(verify).catch(e => {console.error(e); process.exitCode=1;});
