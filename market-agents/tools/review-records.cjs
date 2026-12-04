const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { McpServer } = require("@modelcontextprotocol/sdk/server/mcp.js");
const { StdioServerTransport } = require("@modelcontextprotocol/sdk/server/stdio.js");
const { z } = require("zod");

const root = path.resolve(__dirname, "..");
const recordDir = process.env.MARKET_REVIEW_RECORD_DIR || path.join(root, "records");
const server = new McpServer({ name: "market-review-records", version: "1.0.0" });

function response(data) {
  return { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data };
}

server.registerTool("save_review_record", {
  description: "追加一条复盘记录，用于保存已核对的证据、初步与最终结果、待决定事项和可供另一日期验证的发现。",
  inputSchema: {
    trade_date: z.iso.date().describe("本次复盘的日期，YYYY-MM-DD"),
    state: z.enum(["awaiting_decision", "complete", "partial"]),
    initial_result: z.string(),
    evidence: z.array(z.string()),
    conclusion_or_question: z.string(),
    decision: z.string().optional(),
    candidate_method: z.string().optional(),
  },
  annotations: { readOnlyHint: false, destructiveHint: false, idempotentHint: true, openWorldHint: false },
}, (entry) => {
  const id = crypto.createHash("sha256").update(JSON.stringify(entry)).digest("hex");
  fs.mkdirSync(recordDir, { recursive: true });
  try {
    fs.writeFileSync(
      path.join(recordDir, id + ".json"),
      JSON.stringify({ recorded_at: new Date().toISOString(), ...entry }, null, 2) + "\n",
      { flag: "wx" },
    );
  } catch (error) {
    if (error.code !== "EEXIST") throw error;
  }
  return response({ status: "saved", record_id: id });
});

server.connect(new StdioServerTransport()).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
