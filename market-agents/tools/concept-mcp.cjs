const { execFile } = require("node:child_process");
const path = require("node:path");
const { McpServer } = require("@modelcontextprotocol/sdk/server/mcp.js");
const { StdioServerTransport } = require("@modelcontextprotocol/sdk/server/stdio.js");
const { z } = require("zod");

const python = process.env.DG_HERMES_DG_PYTHON;
const dgTools = process.env.DG_HERMES_TOOLS_DIR;
if (!python || !dgTools) throw new Error("未配置 DG 解释器或工具目录。");

const server = new McpServer({ name: "market-concept-facts", version: "1.0.0" });
const worker = path.join(__dirname, "concept_facts.py");

server.registerTool("get_concept_review_facts", {
  description: "按日期一次性取 DG 领涨概念复盘数据。核对交易日，按两天各自成分计算，并标明可能改变结论的证据缺口。",
  inputSchema: z.strictObject({ trade_date: z.iso.date().describe("报告日期，YYYY-MM-DD") }),
  annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false },
}, ({ trade_date }, { signal }) => new Promise(resolve => {
  execFile(python, ["-B", worker, trade_date], { signal, timeout: 300_000 }, (error, stdout, stderr) => {
    const fail = message => resolve({ isError: true, content: [{ type: "text", text: message }] });
    if (error) {
      if (stderr && !signal?.aborted) console.error(stderr);
      fail("领涨概念统计未完成。保留已核对证据，检查 DG 分区或工作进程后再试。");
      return;
    }
    try {
      const result = JSON.parse(stdout);
      resolve({ content: [{ type: "text", text: JSON.stringify(result) }], structuredContent: result });
    } catch {
      fail("领涨概念统计返回格式异常。");
    }
  });
}));

server.connect(new StdioServerTransport()).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
