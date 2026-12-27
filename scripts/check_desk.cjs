"use strict";
// Optional local Chromium regression test. Run with Node 18+ and Playwright.
// node scripts/check_desk.cjs [absolute path to the Windows BoardAgent.exe]
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const os = require("node:os");
const net = require("node:net");
const {spawn} = require("node:child_process");
const {once} = require("node:events");
const {chromium} = require("playwright");
const checkBridge = require("./check_eda_bridge.cjs");

async function verify(page, url, folder) {
  const errors = [];
  page.on("pageerror", e => errors.push(String(e)));
  page.on("dialog", d => d.accept());
  page.setDefaultTimeout(15000);
  await page.goto(url);
  await page.locator("#mode").evaluate(input => {
    input.value = "offline";
    input.dispatchEvent(new Event("change"));
  });
  const go = async (key, number) => {
    if (key) {
      await page.locator("#openExamples").click();
      await page.locator("#standbySample" + key).click();
    }
    await page.locator("#analyze:enabled").click();
    await page.locator(".round").nth(number - 1).waitFor({state: "attached"});
    await page.locator("#analyze:enabled").waitFor();
  };
  const download = async selector => {
    if (selector.startsWith("#save")) await page.locator("#exportMenu summary").click();
    const [file] = await Promise.all([page.waitForEvent("download"), page.locator(selector).click()]);
    return fs.readFileSync(await file.path(), "utf8");
  };
  for (const [key, count] of Object.entries({A:2, B:3, C:2, D:3, E:2, F1:1, F2:3, G:2, H:1, I:2})) {
    for (let n = 1; n <= count; n++) {
      if (n > 1) await page.locator(".nextDemo").click();
      await go(n === 1 ? key : null, n);
      const hero = page.locator(".round[open] .reportHero").last();
      assert.match(await hero.innerText(), /模拟数据/);
      assert.equal((await hero.innerText()).includes("受控复测通过"),
        n === count && ["B","D","E","F2","G"].includes(key), key);
      if (key === "I" && n === 2) {
        const frame = page.locator(".round[open] .crashPanel").last();
        assert.match(await frame.innerText(), /pulse\.c:8/);
        assert.match(await frame.locator(".lineHit").first().innerText(), /counts \/ elapsed_ms/);
        await page.reload();
        await page.locator(".round[open] .crashPanel .lineHit").first().waitFor();
      }
      if (key === "F1") {
        const deck = page.locator(".timelinePanel").first();
        assert.match(await deck.innerText(), /部分匹配/);
        await deck.locator("summary").first().click();
        assert.match(await deck.innerText(), /早 20 ms/);
        const csv = await download(".saveTimeline");
        assert.match(csv, /start_ms,end_ms/);
        assert.equal(csv.trim().split(/\r?\n/).length, 4);
      }
      if (key === "F2" && n === 2) {
        assert.match(await hero.innerText(), /500 ms/);
        assert.match(await hero.innerText(), /暂不通过验收/);
        await page.locator("#toggleEvidence").click();
        await page.locator("#readingsTab").click();
        assert.match(await page.locator("#measurementList").innerText(), /记录为已恢复/);
        assert.doesNotMatch(await page.locator("#measurementList").innerText(), /复测通过/);
        await page.locator("#closeEvidence").click();
      }
    }
    if (key === "D") {
      const history = await download("#saveHistory");
      assert.match(history, /## 第 1 轮[\s\S]*0x28[\s\S]*## 第 3 轮[\s\S]*0x50/);
      await page.reload();
      await page.locator(".round").nth(2).waitFor({state:"attached"});
      assert.equal(history, await download("#saveHistory"));
    }
    for (const width of [360, 768, 1366]) {
      await page.setViewportSize({width, height: 850});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1), key + " overflow");
    }
    await page.locator("#resetCase").click();
  }
  console.log("Passed 10 demos, 21 rounds, responsive layout, history export and reload.");
  const raw = "time_ms,VOUT_V\n" + Array.from({length:11}, (_, i) => i + (i < 5 ? ",5" : ",.1")).join("\n");
  await page.locator("#description").fill("选择异常电压所在区间");
  await page.locator("#files").setInputFiles([{name:"scope.csv", mimeType:"text/csv", buffer:Buffer.from(raw)}]);
  const overlay = page.locator(".windowOverlay");
  await overlay.scrollIntoViewIfNeeded();
  const {x, y, width} = await overlay.boundingBox();
  await page.mouse.move(x + width - 8, y + 40);
  await page.mouse.down();
  await page.mouse.move(x + width / 2, y + 40, {steps:8});
  await page.mouse.up();
  await go(null, 1);
  const signal = async () => JSON.parse(await download("#saveJson")).report.diagnostic.signals[0];
  const reading = await signal();
  assert.deepEqual(reading.selected_window, [5, 10]);
  assert.equal(reading.readings[0].value, "0.100");
  await page.reload();
  await page.locator(".round").first().waitFor();
  await page.locator("#toggleEvidence").click();
  await page.locator(".csvSettings summary").first().click();
  await page.fill("[data-window=start]", "0");
  await page.fill("[data-window=end]", "4");
  await go(null, 2);
  assert.equal((await signal()).readings[0].value, "5.000");
  await page.locator(".windowLine button").click();
  await go(null, 3);
  assert.equal((await signal()).samples, 11);
  console.log("Passed time window selection, reload, second window and reset.");
  await page.locator("#resetCase").click();
  const project = path.join(folder, "PulseDemo");
  for (const dir of ["Core/Src","Core/Inc","Drivers","Logs"]) fs.mkdirSync(path.join(project,dir),{recursive:true});
  for (const [file, data] of Object.entries({
    "Core/Src/main.c": '#include "options.h"\nvoid init(void) {\n huart1.Init.BaudRate = PORT_SPEED;\n}\n',
    "Core/Inc/options.h": "#pragma once\n#define PORT_SPEED 115200U\n",
    "Drivers/hal.c": "void HAL_Init(void) {}",
    "Core/Inc/secrets.h": "#define TEST_KEY 123",
    "Logs/boot.log": "[15 ms] SYSTEM BOOT",
    ".env": "IGNORE_THIS=1"
  })) fs.writeFileSync(path.join(project,file),data);
  await page.locator("#folder").setInputFiles(project);
  const picker = page.locator("#projectPicker");
  await picker.waitFor();
  assert.equal(await picker.locator("#projectFiles input:checked").count(), 2);
  assert.doesNotMatch(await picker.innerText(), /secrets\.h|\.env/);
  await page.locator("#projectSearch").fill("Drivers");
  assert.equal(await picker.locator("#projectFiles input").count(), 1);
  await page.locator("#projectMark").click();
  await page.locator("#projectClear").click();
  await page.locator("#projectSearch").fill("");
  await page.locator("#projectRam").check();
  await page.locator("#addProject").click();
  if (!(await page.locator("#filePanel").isVisible())) await page.locator("#toggleEvidence").click();
  await page.locator("#filesList li").nth(1).waitFor();
  assert(await page.locator("#memoryOnlySoftware").isChecked());
  await page.locator("#description").fill("串口无输出，检查工程");
  await go(null, 1);
  const exported = JSON.parse(await download("#saveJson"));
  assert(exported.evidence.some(item => item.name.endsWith("Core/Src/main.c")));
  assert(!exported.evidence.some(item => item.name.endsWith("hal.c")));
  await page.locator("#resetCase").click();
  console.log("Passed project filtering, local preview and RAM-only import.");
  await checkBridge({page, url, go});
  assert.deepEqual(errors, []);
}

async function run(check = verify) {
  const root = path.resolve(__dirname, "..");
  const tempRoot = fs.realpathSync(os.tmpdir());
  const folder = fs.mkdtempSync(path.join(tempRoot, "board-desk-test-"));
  const server = net.createServer();
  server.listen(0, "127.0.0.1");
  await once(server, "listening");
  const port = String(server.address().port);
  await new Promise(resolve => server.close(resolve));
  const url = "http://127.0.0.1:" + port;
  const executable = process.argv[2] ? path.resolve(process.argv[2]) : null;
  const args = executable ? ["--no-browser", "--port", port]
    : ["-B", "-X", "utf8", "-m", "board_agent.web", "--env-file", path.join(folder, "unused.env"), "--port", port];
  const proc = spawn(executable || process.env.PYTHON || "python", args, {
    windowsHide: true, cwd: executable ? folder : root, stdio: ["ignore","pipe","inherit"],
    env: {...process.env, BOARD_AGENT_SESSIONS: path.join(folder, "sessions")}
  });
  let browser, failure;
  try {
    await Promise.race([once(proc.stdout, "data"), once(proc, "exit").then(() => {throw Error("server exited");})]);
    browser = await chromium.launch({headless: true, executablePath: process.env.BOARD_TEST_CHROMIUM});
    const context = await browser.newContext({locale:"zh-CN", viewport: {width:1366, height:850}});
    await context.route("**/*", route => new URL(route.request().url()).origin === url
      ? route.continue() : route.abort());
    const page = await context.newPage();
    await check(page, url, folder);
  } catch (err) {
    failure = err;
    throw err;
  } finally {
    if (browser) await browser.close();
    if (proc.exitCode === null && proc.signalCode === null) {
      const finished = once(proc, "exit");
      proc.kill();
      await finished;
    }
    if (path.dirname(fs.realpathSync(folder)) === tempRoot && path.basename(folder).startsWith("board-desk-test-")) {
      try {
        fs.rmSync(folder, {recursive:true, force:true, maxRetries:8, retryDelay:250});
      } catch (err) {
        // Do not conceal a failed browser assertion behind a Windows file lock.
        if (!failure) throw err;
        console.warn("Test cleanup failed:", err.code, folder);
      }
    }
  }
}

module.exports = run;
if (require.main === module) run().catch(e => {console.error(e); process.exitCode = 1;});
