// One multi-turn inference call for the Board Agent.
//
// The default headless runner is disabled by the patch that launches this file,
// and `tools: []` is passed explicitly, so the model process has no host tool at
// all.  Tool use travels through the JSON action protocol implemented in
// board_agent/agent.py — the seven read-only hardware and knowledge tools are executed by
// Python, never here.
const { randomUUID } = require("node:crypto");

exports.name = "board-agent-inference";
exports.inject = ["llm", "attachments", "agentDefaultModel", "appExit"];
exports.apply = function (ctx) {
  run(ctx).then(
    result => {
      process.stdout.write(JSON.stringify(result) + "\n");
      ctx.appExit(0);
    },
    error => {
      process.stderr.write("Board Agent: " + error.message + "\n");
      ctx.appExit(1);
    }
  );
};

function renderMessages(messages) {
  const parts = [];
  for (const message of messages) {
    const label = message.role === "user" ? "用户"
      : message.role === "assistant" ? "助手"
      : "工具结果 " + (message.name || message.tool_call_id || "");
    parts.push("【" + label + "】\n" + (message.text || ""));
  }
  return parts.join("\n\n");
}

async function run(ctx) {
  await ctx.get("loader")?.await();
  const input = [];
  for await (const chunk of process.stdin) input.push(chunk);
  const request = JSON.parse(Buffer.concat(input).toString("utf8"));
  const route = ctx.agentDefaultModel.currentSelection();

  const content = [{ type: "text", text: renderMessages(request.messages || []) }];
  for (const message of request.messages || []) {
    for (const image of message.images || []) {
      const attachment = await ctx.attachments.saveImage({
        name: (message.name || "evidence") + ".jpg",
        mediaType: "image/jpeg",
        data: Buffer.from(image, "base64")
      });
      content.push({ type: "image", attachment });
    }
  }

  const message = { id: randomUUID(), role: "user", source: { kind: "user" }, content };
  const text = new Map();
  const stream = ctx.llm.stream({
    provider: route.provider,
    model: route.model,
    messages: [message],
    system: request.system,
    tools: [],
    maxTokens: 12000,
    signal: AbortSignal.timeout(150000)
  });
  for await (const chunk of stream) {
    if (chunk.type === "text-delta") {
      text.set(chunk.index, (text.get(chunk.index) || "") + chunk.text);
    }
    if (chunk.type === "block-end" && chunk.block?.type === "text") {
      text.set(chunk.index, chunk.block.text);
    }
    if (chunk.type === "finish" && chunk.reason.kind !== "stop") {
      throw new Error(chunk.reason.failure?.message || chunk.reason.kind);
    }
  }
  const answer = [...text.values()].join("").trim();
  if (!answer) throw new Error("模型返回空结果，请检查 Harness 的模型和账户连接。");
  return { text: answer, toolCalls: [], provider: route.provider, model: route.model };
}
