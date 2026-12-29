/* Local preview only, including invalid input and explicit instrument settings. */
const assert = require("node:assert/strict");
const run = require("./check_desk.cjs");
const path = require("node:path"), fs = require("node:fs");

async function verify(page, url) {
  const errors = [], sent = [];
  const out = process.env.BOARD_TEST_OUTPUT;
  const $ = s => page.locator(s), click = s => $(s).click();
  page.setDefaultTimeout(10000);
  page.on("pageerror", e => errors.push(String(e)));
  page.on("request", r => { if (r.url().endsWith("/api/review")) sent.push(r.url()); });
  const save = async name => {
    if (!out) return;
    fs.mkdirSync(out,{recursive:true});
    await page.screenshot({path:path.join(out,name+".png"),animations:"disabled"});
  };
  const upload = async list => {
    await $("#files").setInputFiles(list);
    await $("#filesList>li").nth(list.length-1).waitFor({state:"attached"});
    if (await $("#closeEvidence").isVisible()) await click("#closeEvidence");
    await $("#openInspection:enabled").waitFor();
  };
  const csv = raw => ({name:"supply.csv",mimeType:"text/csv",buffer:Buffer.from(raw)});
  try {
    await page.goto(url);
    await $("#description").fill("检查仪器输入。");
    await upload([csv("time_ms,OUT_V\n0,0\n0,1\n3,2\n")]);
    await click("#openInspection");
    await $("#inspectionDialog[open]").waitFor();
    assert.match(await $("#inspectionHealth").innerText(), /严格递增/);
    assert.match(await $("#inspectionSub").innerText(), /未调用模型/);
    await save("bad-axis");
    await click("#inspectionConfirm");
    await $("#filesList").waitFor();
    await click("#closeEvidence");
    await page.reload({waitUntil:"networkidle"});
    const photo = await page.evaluate(()=>{
      const canvas = document.createElement("canvas");
      canvas.width=240;canvas.height=135;
      const ctx = canvas.getContext("2d");
      ctx.fillStyle="#16493c";ctx.fillRect(0,0,240,135);
      ctx.fillStyle="#def";ctx.font="20px sans-serif";ctx.fillText("TEST  001",55,77);
      return canvas.toDataURL().split(",")[1];
    });
    await upload([csv("time_ms,OUT_V\n0,3.3\n1,3.3\n2,3.3\n3,3.3\n"),
      {name:"board.png",mimeType:"image/png",buffer:Buffer.from(photo,"base64")},
      {name:"boot.log",mimeType:"text/plain",buffer:Buffer.from("[1 ms] BOOT\napi_key=sk-abcdefghijklmnopqrstuvwxyz123456\n")}]);
    await click("#toggleEvidence");
    await $(".csvSettings>summary").first().click();
    await $(".captureSetup>summary").first().click();
    await $('[data-setup="probe_factor"]').first().fill("10");
    await $('[data-setup="channel_factor"]').first().fill("1");
    await click("#closeEvidence");
    await click("#openInspection");
    await $("#inspectionDialog[open]").waitFor();
    assert.match(await $("#inspectionHealth").innerText(), /10×/);
    await page.getByRole("button",{name:"查看图片和文档"}).click();
    await page.waitForFunction(()=>document.querySelector(".scopeFile img")?.naturalWidth>0);
    await page.getByRole("button",{name:"查看日志及文本"}).click();
    const text = await $("#inspectionScope").innerText();
    assert(text.includes("BOOT") && !text.includes("abcdefghijklmnopqrstuvwxyz"));
    await save("factor");
    await $("#inspectionHealth .inspectLink").first().click();
    await $('[data-setup="channel_factor"]').first().fill("10");
    await click("#closeEvidence");
    await click("#openInspection:enabled");
    await $("#inspectionDialog[open]").waitFor();
    assert.doesNotMatch(await $("#inspectionHealth").innerText(), /暂停使用/);
    assert.equal(sent.length,0);
    assert.deepEqual(errors,[]);
    console.log("Passed blocked axis, setup repair, thumbnail, redacted excerpt and draft-only checks.");
  } catch(err) {
    await save("failure");
    console.error("Page errors",errors);
    throw err;
  }
}
run(verify).catch(e=>{console.error(e);process.exitCode=1;});
