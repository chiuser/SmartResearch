"""Bounded, read-only calculations for the leading-concepts task."""
from datetime import date
import json
import os
from pathlib import Path
import sys

import duckdb

PARTITIONS = ("dc_daily", "dc_index", "dc_member", "daily", "dc_member", "daily")
REPORT_ROWS = 3
MINIMUM_CLOSE_LIMITS = 4

BOARD_FACTS = """
WITH candidates AS MATERIALIZED (
    SELECT board.ts_code AS code, label.name, board.pct_change
    FROM read_parquet(?) AS board
    LEFT JOIN read_parquet(?) AS label
      ON label.ts_code = board.ts_code AND label.trade_date = board.trade_date
    WHERE board.trade_date = ? AND board.category = '概念板块' AND board.pct_change > 0
      AND (label.name IS NULL OR NOT starts_with(label.name, '昨日'))
), current_matches AS MATERIALIZED (
    SELECT c.code, members.con_code AS stock, members.name, quote.pct_chg, quote.vol, quote.amount
    FROM candidates AS c
    JOIN read_parquet(?) AS members ON members.ts_code = c.code AND members.trade_date = ?
    LEFT JOIN read_parquet(?) AS quote
      ON quote.ts_code = members.con_code AND quote.trade_date = members.trade_date
), current_totals AS (
    SELECT code, count(stock) AS members, count(pct_chg) AS traded,
           count(*) FILTER (WHERE pct_chg > 0) AS up,
           count(*) FILTER (WHERE pct_chg < 0) AS down,
           sum(vol) AS volume, sum(amount) AS amount
    FROM current_matches GROUP BY code
), previous_totals AS (
    SELECT c.code, count(members.con_code) AS members, count(quote.pct_chg) AS traded,
           sum(quote.vol) AS volume, sum(quote.amount) AS amount
    FROM candidates AS c
    JOIN read_parquet(?) AS members ON members.ts_code = c.code AND members.trade_date = ?
    LEFT JOIN read_parquet(?) AS quote
      ON quote.ts_code = members.con_code AND quote.trade_date = members.trade_date
    GROUP BY c.code
), ranked_stocks AS (
    SELECT code, stock, name, pct_chg,
           row_number() OVER (PARTITION BY code ORDER BY pct_chg DESC, stock) AS rank
    FROM current_matches WHERE pct_chg > 0
), top_stocks AS (
    SELECT code, list(struct_pack(code := stock, name := name, pct_chg := pct_chg) ORDER BY rank) AS stocks
    FROM ranked_stocks WHERE rank <= ? GROUP BY code
)
SELECT c.code, c.name, c.pct_change,
       today.members AS members, today.traded AS traded, today.up AS up, today.down AS down,
       today.volume AS volume, today.amount AS amount,
       yesterday.members AS previous_members, yesterday.traded AS previous_traded,
       yesterday.volume AS previous_volume, yesterday.amount AS previous_amount,
       top_stocks.stocks
FROM candidates AS c
LEFT JOIN current_totals AS today USING (code)
LEFT JOIN previous_totals AS yesterday USING (code)
LEFT JOIN top_stocks USING (code)
ORDER BY c.pct_change DESC, c.code
"""


def board_facts(files, day, previous):
    board, labels, members, daily, previous_members, previous_daily = map(str, files)
    with duckdb.connect(config={"threads": 1, "temp_directory": ""}) as connection:
        connection.execute("SET max_temp_directory_size = '0B'")
        cursor = connection.execute(BOARD_FACTS, [
            board, labels, day, members, day, daily, previous_members, previous, previous_daily, REPORT_ROWS,
        ])
        return [dict(zip((column[0] for column in cursor.description), row)) for row in cursor.fetchall()]


def summarize(boards, market_today, market_previous):
    leaders = []
    possible_diffusion = []
    unavailable = 0
    for row in boards:
        if row["name"] is None or not row["traded"] or not row["previous_traded"] or any(
            row[field] is None for field in ("amount", "previous_amount", "volume", "previous_volume")
        ):
            unavailable += 1
            continue

        gained_amount = row["amount"] > row["previous_amount"]
        share = row["volume"] / market_today["sum_vol"]
        previous_share = row["previous_volume"] / market_previous["sum_vol"]
        broad = row["up"] * 2 > row["traded"] and gained_amount and share > previous_share
        can_diffuse = gained_amount and row["up"] - MINIMUM_CLOSE_LIMITS > row["down"]
        if broad:
            leaders.append({
                "code": row["code"], "name": row["name"], "pct_change": row["pct_change"],
                "members": row["members"], "traded": row["traded"], "up": row["up"], "down": row["down"],
                "flat": row["traded"] - row["up"] - row["down"],
                "unmatched_members": row["members"] - row["traded"],
                "previous_members": row["previous_members"], "previous_traded": row["previous_traded"],
                "up_share": row["up"] / row["traded"],
                "amount": row["amount"], "previous_amount": row["previous_amount"],
                "volume_share": share, "previous_volume_share": previous_share,
                "close_limit_up_count": None, "top_stocks": row["stocks"] or [],
            })
        if can_diffuse:
            possible_diffusion.append({"code": row["code"], "name": row["name"], "pct_change": row["pct_change"]})

    return {
        "positive_concepts": len(boards), "breadth_and_volume_qualifiers": len(leaders),
        "breadth_and_volume_leaders": leaders[:REPORT_ROWS],
        "concepts_with_missing_evidence": unavailable, "possible_diffusion_count": len(possible_diffusion),
        "highest_gain_possible_diffusion": possible_diffusion[:REPORT_ROWS],
        "close_limit_up_source_available": False,
    }


def calculate(report_date, datasets, root, query_dataset, select_partition, dataset_variant):
    scope = {"partition_key": report_date}
    calendar = query_dataset(
        datasets["trade_cal"], root=root, scope=scope, fields=["is_open", "pretrade_date"],
        filters=[{"field": "exchange", "op": "eq", "value": "SSE"}], limit=1,
    )
    result = {"trade_date": report_date}
    if not calendar["rows"]:
        return result | {"status": "partial", "reason": "DG 未提供报告日的上交所交易日历证据。"}
    report = calendar["rows"][0]
    if not report["is_open"]:
        return result | {"status": "non_trading_day", "reason": "上交所当日休市。"}
    if report["pretrade_date"] is None or report["pretrade_date"] >= date.fromisoformat(report_date):
        return result | {"status": "partial", "reason": "DG 未提供有效的上一交易日。"}
    previous = report["pretrade_date"].isoformat()
    result["previous_date"] = previous

    source_dates = (report_date, report_date, report_date, report_date, previous, previous)
    files = []
    sources = [{"dataset_id": "trade_cal", "trade_date": report_date}]
    missing = []
    for key, day in zip(PARTITIONS, source_dates):
        entry = datasets[key]
        asset = dataset_variant(entry, None)
        path, _, _ = select_partition(entry, asset, root, {"partition_key": day})
        if path.is_file():
            files.append(path)
            sources.append({"dataset_id": key, "trade_date": day, "asset": asset.asset_key})
        else:
            missing.append({"dataset_id": key, "trade_date": day})
    result["sources"] = sources
    if missing:
        return result | {"status": "partial", "reason": "DG 缺少所需行情分区。", "missing_partitions": missing}

    markets = []
    for day in (report_date, previous):
        aggregate = query_dataset(
            datasets["daily"], root=root, scope={"partition_key": day}, fields=[], limit=1,
            aggregations=[{"op": "sum", "field": field} for field in ("vol", "amount")] + [{"op": "count"}],
        )
        rows = aggregate["rows"]
        if not rows or not (rows[0]["sum_vol"] or 0) > 0:
            return result | {"status": "partial", "reason": f"{day} 的 A 股日线缺少有效市场成交量。"}
        markets.append(rows[0])
    result["market"] = {"report_day": markets[0], "previous_day": markets[1], "volume_unit": "手", "amount_unit": "千元"}

    boards = board_facts(files, date.fromisoformat(report_date), date.fromisoformat(previous))
    facts = summarize(boards, *markets)
    reasons = []
    if facts["possible_diffusion_count"]:
        reasons.append("缺少逐只收盘涨停证据，仍可能改变领涨排序。")
    if facts["concepts_with_missing_evidence"]:
        reasons.append("部分上涨概念缺分类、成分或可匹配行情。")
    if not boards:
        reasons.append("未取得有可用涨幅的上涨概念。")
    return result | facts | {"status": "partial" if reasons else "complete", "evidence_gaps": reasons}


def main():
    dg_home = os.environ["DG_HERMES_TOOLS_DIR"]
    sys.path.insert(0, dg_home)
    from catalog import load_datasets
    from data_tools import DEFAULT_LAKE_ROOT, dataset_variant, query_dataset, select_partition

    report_date = sys.argv[1]
    if date.fromisoformat(report_date).isoformat() != report_date:
        raise ValueError("报告日期使用 YYYY-MM-DD。")
    result = calculate(report_date, load_datasets(), Path(DEFAULT_LAKE_ROOT).resolve(),
                       query_dataset, select_partition, dataset_variant)
    print(json.dumps(result, ensure_ascii=False, allow_nan=False))


if __name__ == "__main__":
    main()
