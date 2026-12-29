/* No external network, case labels never enter the diagnostic endpoint. */
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const run = require("./check_desk.cjs");

async function verify(page, url) {
  const errors = [], calls = [], out = process.env.BOARD_TEST_OUTPUT;
  const $ = s => page.locator(s), click = s => $(s).click();
  const shot = async name => {
    if (!out) return;
    fs.mkdirSync(out,{recursive:true});
    await page.mouse.move(0,0);
    await page.screenshot({path:path.join(out, name+".png"), animations:"disabled"});
  };
  const fit = async s => assert(await $(s).evaluate(e => e.scrollWidth <= e.clientWidth+2), s + " overflow");
  page.setDefaultTimeout(15000);
  page.on("pageerror", e => errors.push(String(e)));
  page.on("request", r => { if (r.method() === "POST") calls.push(r.url().split("/api/").pop()); });
  await page.goto(url);
  await $("#description").fill("未提交的现场草稿");
  await click("#openBlind");
  await click("#replayTab");
  await page.getByText("还没有可回放的诊断").waitFor();
  await click("#blindTab");
  await $("#blindSeed").fill("2147483648");
  await click("#blindRun");
  assert.match(await $("#blindStatus").textContent(), /整数/);
  await $("#blindSeed").fill("20261228");
  await click("#blindRun");
  await $("#labBody .labItem").first().waitFor({timeout:35000});
  assert.equal(await $(".labList button").count(),16);
  assert.equal(await $("#blindStats .attention").count(),0);
  await $(".labItem").filter({hasText:"周期重启与看门狗"}).click();
  await $(".labSteps button").nth(1).click();
  await click(".labReference summary");
  assert.match(await $(".labReference").innerText(), /500 ms/);
  await shot("blind");
  await $(".labSteps button").last().click();
  assert.match(await $(".labVerdict").first().innerText(), /未见复位/);
  const [download] = await Promise.all([page.waitForEvent("download"),click("#blindExport")]);
  const report = fs.readFileSync(await download.path(),"utf8");
  assert.match(report,/16\/16.*26\/26.*6\/6.*0\/22/);
  if (out) fs.writeFileSync(path.join(out,"blind-report.md"),report,"utf8");
  assert.equal(report.split("### 第 ").length-1,26);
  assert(!calls.includes("review"));
  await page.keyboard.press("Escape");
  assert.equal(await $("#description").inputValue(),"未提交的现场草稿");
  await $("#description").fill("");
  await click("#openExamples");
  await click("#standbySampleB");
  for (let i=1; i<=3; i++) {
    if (i>1) await click(".nextDemo");
    await click("#analyze:enabled");
    await $(".round[data-round='"+i+"'] .reportHero").waitFor();
    await $("#analyze:enabled").waitFor();
  }
  await $("#description").fill("回放后仍保留的草稿");
  await click("#openBlind");
  await click("#replayTab");
  await $("#repeatRound:enabled").waitFor();
  assert.equal(await $(".labList button").count(),3);
  await click("#repeatRound");
  await $(".labCompare").waitFor();
  assert.match(await $("#repeatNote").innerText(),/均一致/);
  await shot("replay");
  await $(".labList button").first().click();
  assert.equal(await $(".labCompare").count(),0);
  await click("#repeatRound");
  await $(".labCompare").waitFor();
  assert.match(await $("#repeatNote").innerText(),/均一致/);
  assert(!((await $(".labDetail").innerText()).includes("复测验收通过")));
  for (const width of [620,390,320]) {
    await page.setViewportSize({width,height:750});
    for (const selector of ["#blindDialog","#labBody",".labDetail",".labNav"]) await fit(selector);
    if (width===390) await shot("replay-mobile");
    await click("#blindTab");
    await $(".labVerdict").first().waitFor();
    for (const selector of ["#blindDialog","#labBody",".labDetail",".labNav"]) await fit(selector);
    await page.waitForFunction(() => {
      const row = document.querySelector('.labItem[aria-pressed="true"]').getBoundingClientRect();
      const list = document.querySelector(".labList").getBoundingClientRect();
      return row.left >= list.left - 2 && row.right <= list.right + 2;
    });
    if (width===390) await shot("blind-mobile");
    await click("#replayTab");
    await $("#repeatRound").waitFor();
  }
  await page.keyboard.press("Escape");
  assert.equal(await $("#description").inputValue(), "回放后仍保留的草稿");
  assert.equal(calls.filter(s=>s==="review").length,3);
  await page.setViewportSize({width:1440,height:900});
  await click("#themeToggle");
  await click("#openBlind");
  await $(".labItem").filter({hasText:"地址参数与总线地址"}).click();
  await $(".labSteps button").last().click();
  await click(".labReference summary");
  await shot("blind-light");
  assert.deepEqual(errors,[]);
  console.log("Passed isolated benchmark, export, real round replay, input separation, light theme and mobile.");
}
run(verify).catch(e => {console.error(e);process.exitCode=1;});
