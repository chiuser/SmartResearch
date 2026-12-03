const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");
const { McpServer } = require("@modelcontextprotocol/sdk/server/mcp.js");
const { StdioServerTransport } = require("@modelcontextprotocol/sdk/server/stdio.js");
const { z } = require("zod");

const root = path.resolve(__dirname, "..");
const archive = JSON.parse(fs.readFileSync(path.join(root, "data", "facts.json"), "utf8"));
const recordDir = process.env.MARKET_REVIEW_RECORD_DIR || path.join(root, "records");
const server = new McpServer({ name: "market-review", version: "1.0.0" });

const tradeDate = z.enum(Object.keys(archive.sessions));
const boardCode = z.string().regex(/^BK[0-9]{4}\.DC$/);
const offset = z.number().int().nonnegative().default(0);
// At most this many rows are returned in a page to keep tool output bounded.
const limit = z.number().int().min(1).max(20).default(10);

function response(data) {
  return { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data };
}

function preview(rows, start, size) {
  return {
    total: rows.length,
    offset: start,
    next_offset: start + size < rows.length ? start + size : null,
    rows: rows.slice(start, start + size),
  };
}

function tier(row) {
  if (row.pct_change <= 0 || row.amount_change == null || row.amount_change <= 0) return 4;
  const breadth = row.up > row.traded / 2 && row.volume_share > row.previous_volume_share;
  const diffusion = row.limit_up >= 4 && row.up - row.limit_up > row.down;
  if (breadth && diffusion) return 1;
  if (diffusion) return 2;
  if (breadth) return 3;
  return 4;
}

function summarize(board) {
  const { common, members, top_stocks, ...metrics } = board;
  return metrics;
}

server.registerTool("list_concept_facts", {
  description: "取报告日及比较日的市场数据与概念指标。method 按量价初排，只列满足至少一条路径的上涨概念。gain 按板块涨幅列出全部上涨概念。",
  inputSchema: { trade_date: tradeDate, view: z.enum(["method", "gain"]).default("method"), offset, limit },
  annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false },
}, ({ trade_date, view, offset, limit }) => {
  const session = archive.sessions[trade_date];
  const ranked = Object.values(session.boards).filter(board => board.pct_change > 0);
  ranked.sort((left, right) =>
    (view === "method" ? tier(left) - tier(right) : 0)
    || right.pct_change - left.pct_change
    || left.code.localeCompare(right.code));
  const results = view === "method" ? ranked.filter(board => tier(board) < 4) : ranked;
  const metrics = results.map(board => ({ ...summarize(board), method_tier: tier(board) }));
  return response({
    trade_date,
    previous_date: session.previous_date,
    market: session.market,
    previous_market: session.previous_market,
    ...preview(metrics, offset, limit),
  });
});

server.registerTool("describe_concept_facts", {
  description: "按板块代码查询两天成分汇总、共同成分对照和个股涨幅前三。可选查成分明细或与另一个指定板块对照成分范围。",
  inputSchema: { trade_date: tradeDate, code: boardCode, reference_code: boardCode.optional(), members: z.boolean().default(false), offset, limit },
  annotations: { readOnlyHint: true, destructiveHint: false, openWorldHint: false },
}, ({ trade_date, code, reference_code, members, offset, limit }) => {
  const session = archive.sessions[trade_date];
  const board = session.boards[code];
  if (!board) return response({ trade_date, code, status: "no_match" });
  const detail = { trade_date, previous_date: session.previous_date, ...summarize(board), common: board.common, top_stocks: board.top_stocks };
  if (reference_code) {
    const reference = session.boards[reference_code];
    if (!reference) return response({ trade_date, reference_code, status: "no_match" });
    const referenceMembers = new Set(reference.members);
    const shared = board.members.filter(stockCode => referenceMembers.has(stockCode));
    detail.comparison = {
      reference_code,
      reference_members: referenceMembers.size,
      shared_members: shared.length,
      union_members: board.members.length + referenceMembers.size - shared.length,
      shared_close_limits: shared.filter(stockCode => session.stocks[stockCode]?.closed_limit).length,
    };
  }
  if (members) {
    const rows = board.members.map(stockCode => {
      const stock = session.stocks[stockCode];
      return stock ? { code: stockCode, ...stock } : { code: stockCode, has_quote: false };
    });
    detail.members = preview(rows, offset, limit);
  }
  return response(detail);
});

server.registerTool("save_review_record", {
  description: "追加一条复盘记录，用于保存已核对的证据、初步与最终结果、待决定事项和可供另一日期验证的发现。",
  inputSchema: {
    trade_date: tradeDate,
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
