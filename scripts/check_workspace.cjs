/* Exercise the real workspace in an isolated browser + temporary session directory. */
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const run = require("./check_desk.cjs");

async function verify(page, url, folder) {
  const errors = [];
  const out = process.env.BOARD_TEST_OUTPUT;
  if (out) fs.mkdirSync(out, {recursive: true});
  const $ = selector => page.locator(selector);
  const click = selector => $(selector).click();
  const snap = async name => {
    if (out) {
      await page.mouse.move(1, 1);
      await page.screenshot({path: path.join(out, name + ".png"), animations: "disabled"});
    }
  };
  const size = (width, height) => page.setViewportSize({width, height});
  const verifyFit = async () => {
    const problems = await page.evaluate(() => {
      const result = [];
      for (const selector of ["html", "#canvas", ".composeTools", "#appHeader", "#sidebar",
                              "#evidenceDrawer", ".reportHero", "#composer", "#organizeDialog"]) {
        const box = document.querySelector(selector);
        if (box?.clientWidth && box.scrollWidth > box.clientWidth + 2)
          result.push([selector, box.clientWidth, box.scrollWidth]);
      }
      const send = document.getElementById("analyze").getBoundingClientRect();
      if (send.bottom > innerHeight + 1 || send.right > innerWidth + 1) result.push("send offscreen");
      return result;
    });
    assert.deepEqual(problems, [], JSON.stringify(page.viewportSize()));
  };
  const ready = () => $("#analyze:enabled").waitFor();
  const save = async () => {
    await click("#saveOrganization");
    await $("#organizeDialog").waitFor({state: "hidden"});
  };
  const create = async name => {
    await click("#createProject");
    await $("#organizeName").fill(name);
    await save();
  };
  const demo = async id => {
    await click("#starterTree [data-example=" + id + "]");
    await $(".readySample").waitFor();
    await ready();
    assert.ok(await $("#demoMode").isVisible());
    await click("#analyze");
    await $(".round[open] .reportHero").waitFor();
    await ready();
  };
  const edit = async (title, target) => {
    await click("#editSession");
    await $("#organizeName").fill(title);
    await $("#pinSession").check();
    await $("#projectSelect").selectOption({label: target});
    await save();
    assert.equal(await $("#sessionName").textContent(), title);
    assert.equal(await $("#projectName").textContent(), target);
  };
  page.on("pageerror", err => errors.push(String(err)));
  page.setDefaultTimeout(9000);
  try {
    await size(1440, 900);
    await page.goto(url);
    await page.waitForLoadState("networkidle");
    await verifyFit();
    await snap("start");
    await click("#themeToggle");
    await page.reload({waitUntil: "networkidle"});
    assert.equal(await $("html").getAttribute("data-theme"), "light");
    await snap("light");
    await click("#themeToggle");
    await click("#hideSidebar");
    await page.reload({waitUntil: "networkidle"});
    assert.ok(await $("#showSidebar").isVisible());
    await click("#showSidebar");
    await click("#openConfig");
    await $("#mode").selectOption("offline");
    await click("#configForm button[type=submit]");
    const project = "传感器节点 · Rev B";
    await create(project);
    assert.equal(await $("#projectName").textContent(), project);
    await click("#createProject");
    await $("#organizeName").fill("  " + project);
    await click("#saveOrganization");
    await $("#organizeError:not(:empty)").waitFor();
    await page.keyboard.press("Escape");
    const input = $("#description");
    await input.fill("输入测试，保留草稿");
    await input.press("Shift+Enter");
    assert.ok((await input.inputValue()).includes("\n"));
    await input.evaluate(field => field.dispatchEvent(new KeyboardEvent("keydown", {
      key: "Enter", isComposing: true, bubbles: true
    })));
    assert.equal(await $(".round").count(), 0);
    page.once("dialog", d => d.dismiss());
    await page.keyboard.press("Control+i");
    assert.ok((await input.inputValue()).includes("保留草稿"));
    await input.fill("");
    await demo("D");
    await edit("I²C 地址无应答", project);
    await click("#toggleEvidence");
    await verifyFit();
    await snap("diagnosis");
    await click("#closeEvidence");
    await click("#addReading");
    assert.ok(await $("#measurementPoint").isVisible());
    await page.keyboard.press("Escape");
    await page.keyboard.press("Control+i");
    await $("#canvas.landing").waitFor();
    await demo("B");
    await edit("串口波特率偏差", project);
    await create("降压电源 · Rev A");
    await demo("C");
    await edit("输出纹波复测", "降压电源 · Rev A");
    await page.keyboard.press("Control+i");
    await verifyFit();
    await snap("projects");
    await page.keyboard.press("Control+k");
    await $("#historyQuery").fill("传感器 I²C");
    assert.equal(await $(".sessionItem").count(), 1);
    await snap("search");
    await click(".sessionItem");
    await ready();
    assert.equal(await $("#sessionName").textContent(), "I²C 地址无应答");
    await page.reload({waitUntil:"networkidle"});
    await ready();
    assert.equal(await $("#projectName").textContent(), project);
    assert.ok(await $("#projectTree [aria-current=true] .i-pin").isVisible());
    await click("#toggleEvidence");
    await verifyFit();
    await snap("analysis");
    await click("#closeEvidence");
    await click(".nextDemo");
    await ready();
    await click("#analyze");
    await $(".round").nth(1).waitFor();
    await ready();
    assert.equal(await $(".round[open]").count(), 1);
    assert.equal(await $("#sessionName").textContent(), "I²C 地址无应答");
    await snap("followup");
    for (const width of [1024, 820, 768, 390, 360, 320]) {
      await size(width, width === 320 ? 640 : 844);
      await verifyFit();
    }
    await size(390, 844);
    await snap("phone");
    await click("#showSidebar");
    await $("#sidebar").waitFor();
    await snap("mobileProjects");
    await page.keyboard.press("Escape");
    assert.ok(await $("#sidebar").isHidden());
    await click("#addReading");
    assert.ok(await $("#measurementPoint").isEditable());
    await click("#filesTab");
    await verifyFit();
    await snap("mobileEvidence");
    await click("#closeEvidence");
    await click("#showSidebar");
    await create("新设备");
    assert.ok(await $("#sidebar").isHidden());
    assert.equal(await $("#projectName").textContent(), "新设备");
    await snap("mobileHome");
    await size(1440, 900);
    await click("#projectTree [title='管理项目 新设备']");
    await $("#organizeName").fill("采集节点");
    await save();
    assert.equal(await $("#projectName").textContent(), "采集节点");
    await click("#projectTree [title='管理项目 采集节点']");
    page.once("dialog", d => d.accept());
    await click("#dissolveProject");
    await $("#organizeDialog").waitFor({state: "hidden"});
    assert.equal(await $("#projectName").textContent(), "我的诊断");
    const directory = path.join(folder, "测试固件");
    fs.mkdirSync(directory);
    fs.writeFileSync(path.join(directory, "main.c"), "int main(void) { return 0; }");
    await $("#folder").setInputFiles(directory);
    await $("#groupFolder").check();
    await $("#projectRam").check();
    await click("#addProject");
    await $("#projectPicker").waitFor({state: "hidden"});
    await ready();
    assert.equal(await $("#projectName").textContent(), "测试固件");
    assert.equal(await $("#memoryToggle").getAttribute("aria-checked"), "true");
    await click("#openConfig");
    await $("#mode").selectOption("offline");
    await click("#configForm button[type=submit]");
    await input.fill("界面自动化模拟测试，串口无输出。");
    await input.press("Enter");
    await $(".round .reportHero").waitFor();
    await ready();
    assert.equal(await $("#projectName").textContent(), "测试固件");
    const state = JSON.parse(fs.readFileSync(path.join(folder, "sessions", "workspace.json")));
    assert.equal(Object.keys(state.sessions).length, 4);
    const before = await $("#projectTree .sessionEntry[data-session]").count();
    await click("#projectTree [title='管理项目 传感器节点 · Rev B']");
    page.once("dialog", d => d.accept());
    await click("#dissolveProject");
    await $("#organizeDialog").waitFor({state: "hidden"});
    assert.equal(await $("#projectTree .sessionEntry[data-session]").count(), before);
    await page.keyboard.press("Control+k");
    await $("#historyQuery").fill("模拟诊断 I²C");
    let message = "";
    page.once("dialog", d => { message = d.message(); return d.accept(); });
    await click(".sessionItem");
    assert.match(message, /内存/);
    await $("#historyDialog").waitFor({state: "hidden"});
    await ready();
    assert.equal(await $(".round").count(), 2);
    assert.equal(await $("#projectName").textContent(), "模拟诊断");
    const labPromise = page.waitForEvent("popup");
    await click("#waveLab");
    const lab = await labPromise;
    lab.on("pageerror", err => errors.push(String(err)));
    await lab.locator("#run:enabled").waitFor({timeout: 9000});
    await lab.locator("#offline").check();
    await lab.locator("#run").click();
    await lab.locator("#engine:not(:empty)").waitFor({timeout: 9000});
    if (out) await lab.screenshot({path: path.join(out, "lab.png")});
    await lab.locator("#themeToggle").click();
    await page.waitForFunction(() => document.documentElement.dataset.theme === "light");
    if (out) await lab.screenshot({path: path.join(out, "labLight.png"), animations: "disabled"});
    await lab.setViewportSize({width: 360, height: 780});
    assert.equal(await lab.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true);
    await lab.close();
    assert.equal(await $(".round").count(), 2);
    assert.deepEqual(errors, []);
    console.log("Passed projects, drafts, keyboard, search, reload, attachments, mobile, history and wave lab.");
  } catch (err) {
    await snap("failure");
    console.error(errors);
    throw err;
  }
}

run(verify).catch(err => {console.error(err); process.exitCode = 1;});
