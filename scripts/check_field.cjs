/* The three regression cases use only the bundled, synthetic evidence. */
const assert = require("node:assert/strict");
const path = require("node:path");
const fs = require("node:fs");
const run = require("./check_desk.cjs");

async function verify(page, url) {
  const $ = selector => page.locator(selector);
  const click = selector => $(selector).click();
  const out = process.env.BOARD_TEST_OUTPUT;
  const errors = [], misses = [];
  page.on("pageerror", error => errors.push(error.message));
  page.setDefaultTimeout(9000);
  const snapshot = async name => {
    if (!out) return;
    fs.mkdirSync(out, {recursive:true});
    await page.mouse.move(1, 1);
    await page.screenshot({path:path.join(out, name + ".png"), animations:"disabled"});
  };
  const ready = async () => {
    await $(".round[open] .reportHero").waitFor();
    await $("#analyze:enabled").waitFor();
  };
  const demo = async id => {
    await click("#openExamples");
    await click("#standbySample" + id);
    await $("#analyze:enabled").waitFor();
    assert(await $("#demoOffline").isChecked());
    await click("#analyze");
    await ready();
  };
  const reopen = async () => {
    await page.reload({waitUntil:"networkidle"});
    await ready();
  };
  const previews = async (count, label) => {
    if (!await $("#filePanel").isVisible()) await click("#toggleEvidence");
    await $("#filePanel").waitFor();
    assert.equal(await $("#filesList > li").count(), 3);
    const graphs = $("#filesList .wavePreview canvas.wave:visible");
    await graphs.nth(count-1).waitFor({timeout:3500}).catch(() => {});
    if (await graphs.count() !== count) misses.push(label + " lost retained CSV previews");
    await snapshot(label);
    await click("#closeEvidence");
  };
  try {
    await page.goto(url);
    await demo("C");
    await previews(2,"before");
    await click(".checks .fillCheck");
    if (!await $("#filePanel").isVisible() || await $(".csvSettings[open] details[open]").count() < 2)
      misses.push("C waveform setup routed to wrong control");
    await snapshot("setup");
    await click("#closeEvidence");
    await reopen();
    await previews(2,"reloaded");
    await click("#resetCase");
    await click("#openHistory");
    await click(".sessionItem");
    await ready();
    await previews(2,"reopened");
    await demo("D");
    const check = $(".round[open] .checks input[type=checkbox]").first();
    await check.check();
    assert.match(await $(".checks h3").innerText(), /1\s*\/\s*2/);
    await reopen();
    if (!await check.isChecked()) misses.push("D manual progress lost after reload");
    await snapshot("progress");
    await check.uncheck();
    await reopen();
    assert(!await check.isChecked());
    assert.deepEqual(errors, []);
    assert.deepEqual(misses, []);
    console.log("Verified C setup, CSV reload and history, D manual progress and undo.");
  } catch (error) {
    await snapshot("failure");
    throw error;
  }
}
run(verify).catch(e => {console.error(e); process.exitCode=1;});
