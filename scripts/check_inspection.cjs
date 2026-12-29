/* Browser-to-provider scope regression. All requests stay on loopback. */
const assert = require("node:assert/strict");
const http = require("node:http");
const path = require("node:path");
const fs = require("node:fs");
const {once} = require("node:events");
const run = require("./check_desk.cjs");

async function verify(page, url, folder) {
  const $ = s => page.locator(s), click = s => $(s).click();
  const calls = [], previews = [], errors = [], submissions = [];
  const out = process.env.BOARD_TEST_OUTPUT;
  const capture = async name => {
    if (!out) return;
    fs.mkdirSync(out, {recursive:true});
    await page.mouse.move(2, 2);
    await page.screenshot({path:path.join(out, name + ".png"), animations:"disabled"});
  };
  page.setDefaultTimeout(12000);
  page.on("pageerror", error => errors.push(error.message));
  page.on("request", r => {
    if (r.url() === url + "/api/review/preview") previews.push(r.postDataJSON());
    if (r.url() === url + "/api/review") submissions.push(r.postDataJSON());
  });
  const mock = http.createServer(async (req,res) => {
    let data = "";
    req.setEncoding("utf8");
    for await (const part of req) data += part;
    calls.push(JSON.parse(data));
    const report = {summary:"先核对串口接收设置。", conclusion_status:"hypothesis",
      hypotheses:[{category:"引脚配置", status:"hypothesis", confidence:"medium",
        location:{label:"接收端"}, observation:"用户描述接收异常。", evidence:["E0"],
        counter_evidence:"尚无接收端记录。", repair:"核对设置。", revision:"统一设置。", verify:"复测接收。"}],
      checks:[{id:"check_1", instruction:"读取接收端参数。",expected_if_true:"两端不一致。",
        expected_if_false:"两端一致。",evidence:["E0"]}],out_of_scope_notes:[]};
    const message = calls.length === 1
      ? {role:"assistant",content:null,tool_calls:[{id:"read",type:"function",
        function:{name:"parse_firmware_config",arguments:'{"evidence_id":"E3","start_line":1,"end_line":2}'}}]}
      : {role:"assistant", content:JSON.stringify(report)};
    res.writeHead(200,{"Content-Type":"application/json"});
    res.end(JSON.stringify({choices:[{message}]}));
  });
  mock.listen(0,"127.0.0.1");
  await once(mock,"listening");
  try {
    await page.goto(url);
    await click("#openExamples");
    await click("#standbySampleE");
    await $("#analyze:enabled").waitFor();
    const text = await $("#description").inputValue();
    await click("#openInspection");
    await $("#inspectionDialog[open]").waitFor();
    assert.equal(await $("#inspectionScope input").count(), 0);
    await page.keyboard.press("Escape");
    await $("#analyze:enabled").waitFor();
    assert.equal(await $("#description").inputValue(), text);
    assert.equal(submissions.length, 0);
    const sessions = path.join(folder,"sessions");
    assert.equal(fs.existsSync(sessions) ? fs.readdirSync(sessions).filter(n => /^\d{8}-/.test(n)).length : 0, 0);
    await $("#demoOffline").uncheck();
    await click("#openConfig");
    await $("#mode").selectOption("openai_compat");
    await $("#apiBase").fill("http://127.0.0.1:" + mock.address().port + "/v1");
    await $("#apiKey").fill("LOCAL_DUMMY_TOKEN");
    await $("#apiModel").fill("loopback-test");
    await click("#configForm button[type=submit]");
    await click("#analyze:enabled");
    await $("#inspectionDialog[open]").waitFor();
    assert.equal(calls.length,0);
    assert.equal(submissions.length,0);
    assert(!JSON.stringify(previews).includes("LOCAL_DUMMY_TOKEN"));
    assert.equal(await $("#inspectionScope input:checked").count(), 5);
    await page.getByRole("button",{name:"仅描述",exact:true}).click();
    assert.equal(await $("#inspectionScope input:checked").count(), 1);
    await capture("model-scope");
    await click("#inspectionConfirm");
    await $("#analyze:enabled").waitFor({timeout:40000});
    assert.equal(calls.length, 2, (await $("#status").innerText()).slice(0,180));
    assert.equal(submissions.length, 1);
    assert.deepEqual(submissions[0].model_scope, ["description"]);
    for (const c of calls) {
      const sent = JSON.stringify(c.messages);
      assert(!/(usart\.c|board\.ioc|tx_before|boot\.jsonl|STM32F103|\.epro|\.jsonl)/.test(sent));
      assert(sent.includes("接收端持续乱码"));
    }
    await $(".inspectReceipt summary").click();
    const receipt = await $(".inspectReceipt").innerText();
    assert(receipt.includes("先核对串口接收设置。"), receipt);
    assert((await $(".reportHero").innerText()).includes("同比例偏差"));
    await capture("scope-report");
    await page.reload({waitUntil:"networkidle"});
    await $(".inspectReceipt summary").waitFor();
    // Reload intentionally defaults demo data to local. Opt in to the loopback again.
    await $("#demoOffline").uncheck();
    await click("#openConfig");
    await $("#mode").selectOption("openai_compat");
    await $("#apiBase").fill("http://127.0.0.1:" + mock.address().port + "/v1");
    await click("#configForm button[type=submit]");
    await $("#description").fill("接收端暂时无法复测。");
    await click("#analyze:enabled");
    await $("#inspectionDialog[open]").waitFor();
    assert.equal(await $("#inspectionScope input:checked").count(), 1);
    await click("#inspectionOffline");
    await $(".round[data-round='2'] .reportHero").waitFor();
    assert.equal(calls.length, 2);
    assert(submissions[1].local_only && !submissions[1].provider_config.key);
    await click("#openExamples");
    await click("#standbySampleC");
    await click("#openInspection:enabled");
    await $("#inspectionDialog[open]").waitFor();
    assert.equal(await $("#inspectionHealth .inspectProblem.review").count(), 2);
    assert(await $(".inspectNote code").first().evaluate(e => e.offsetHeight < 25));
    await capture("inspection");
    for (const width of [390,320]) {
      await page.setViewportSize({width,height:770});
      for (const id of ["inspectionDialog","inspectionContent","composer"]) {
        assert(await $("#"+id).evaluate(e => e.scrollWidth <= e.clientWidth + 2), id+" "+width);
      }
      if (width === 390) await capture("inspect-mobile");
    }
    await $("#inspectionHealth .inspectLink").first().click();
    await $("#filesList .csvSettings[open]").first().waitFor();
    assert.deepEqual(errors, []);
    console.log("Passed draft isolation, cancellation, preview, provider tool restriction, reload, local override, mobile and fixes.");
  } catch (err) {
    await capture("failure");
    console.error("Page errors",errors.slice(-3), "status", (await $("#status").textContent()).slice(0,180));
    throw err;
  } finally {
    mock.close();
    mock.closeAllConnections();
  }
}
run(verify).catch(e => { console.error(e); process.exitCode=1; });
