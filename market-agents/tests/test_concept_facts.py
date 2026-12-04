from datetime import date
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
from concept_facts import board_facts, calculate, summarize


class ConceptFactsTest(unittest.TestCase):
    def test_skill_source_uses_supported_tools_and_requires_close_limit_evidence(self):
        skill = Path(__file__).resolve().parents[1] / "workspace/skills/biz_concept_review/SKILL.md"
        text = skill.read_text(encoding="utf-8")
        self.assertIn(f"name: {skill.parent.name}\n", text)
        for retired in ("回放事实包", "list_concept_facts", "describe_concept_facts", "method_tier"):
            self.assertNotIn(retired, text)
        for required in ("describe_dataset", "save_review_record", "只按可核验的同日逐股事实计数", "待核实"):
            self.assertIn(required, text)

    def test_membership_follows_each_day_and_close_limit_evidence_is_unknown(self):
        # Columns use the DG Silver contract, while all outcomes below are independently derived.
        with TemporaryDirectory() as directory:
            root = Path(directory)
            with duckdb.connect() as connection:
                fixtures = [
                    ("board", "ts_code VARCHAR, trade_date DATE, pct_change DOUBLE, category VARCHAR",
                     [("A", "2026-12-03", 6, "概念板块"), ("TRACK", "2026-12-03", 9, "概念板块")]),
                    ("labels", "ts_code VARCHAR, trade_date DATE, name VARCHAR",
                     [("A", "2026-12-03", "测试主题"), ("TRACK", "2026-12-03", "昨日连板")]),
                    ("members_now", "ts_code VARCHAR, trade_date DATE, con_code VARCHAR, name VARCHAR",
                     [("A", "2026-12-03", code, code) for code in ("X", "Y", "Z", "T", "V", "SUSPENDED")]),
                    ("daily_now", "ts_code VARCHAR, trade_date DATE, pct_chg DOUBLE, vol DOUBLE, amount DOUBLE",
                     [(code, "2026-12-03", pct, vol, vol * 2) for code, pct, vol in
                      (("X", 5, 40), ("Y", 5, 30), ("Z", 3, 20), ("T", 2, 10), ("V", 1, 30))]),
                    ("members_before", "ts_code VARCHAR, trade_date DATE, con_code VARCHAR, name VARCHAR",
                     [("A", "2026-12-02", "X", "X"), ("A", "2026-12-02", "W", "W")]),
                    ("daily_before", "ts_code VARCHAR, trade_date DATE, pct_chg DOUBLE, vol DOUBLE, amount DOUBLE",
                     [("X", "2026-12-02", -1, 30, 60), ("W", "2026-12-02", 0, 60, 120),
                      ("Y", "2026-12-02", 4, 500, 1000)]),
                ]
                for name, columns, rows in fixtures:
                    connection.execute(f"CREATE TABLE {name} ({columns})")
                    connection.executemany(f"INSERT INTO {name} VALUES ({','.join('?' for _ in rows[0])})", rows)
                    connection.execute(f"COPY {name} TO '{root / (name + '.parquet')}' (FORMAT PARQUET)")
            facts = board_facts([root / (item[0] + ".parquet") for item in fixtures],
                                date(2026, 12, 3), date(2026, 12, 2))
        result = summarize(facts, {"sum_vol": 400}, {"sum_vol": 600})
        board, = result["breadth_and_volume_leaders"]
        self.assertEqual(result["positive_concepts"], 1)
        self.assertEqual(result["possible_diffusion_count"], 1)
        self.assertEqual((board["members"], board["traded"], board["up"], board["unmatched_members"]), (6, 5, 5, 1))
        self.assertEqual(board["previous_members"], 2)
        self.assertEqual((board["amount"], board["previous_amount"]), (260, 180))
        self.assertAlmostEqual(board["volume_share"], 130 / 400)
        self.assertAlmostEqual(board["previous_volume_share"], 90 / 600)
        self.assertIsNone(board["close_limit_up_count"])
        self.assertEqual([s["code"] for s in board["top_stocks"]], ["X", "Y", "Z"])

    def test_closed_day_exits_before_loading_any_other_dataset(self):
        query = Mock(return_value={"rows": [{"is_open": False, "pretrade_date": date(2026, 12, 2)}]})
        partition = Mock(side_effect=AssertionError("closed day must never resolve a partition"))
        result = calculate("2026-12-06", {"trade_cal": "calendar"}, Path("/"), query, partition, Mock())
        self.assertEqual(result["status"], "non_trading_day")
        self.assertEqual(query.call_count, 1)
        partition.assert_not_called()

    def test_missing_partition_returns_evidence_without_querying_market(self):
        day = "2026-12-03"
        query = Mock(return_value={"rows": [{"is_open": True, "pretrade_date": date(2026, 12, 2)}]})
        with TemporaryDirectory() as directory:
            root = Path(directory)
            dataset_ids = ("trade_cal", "dc_daily", "dc_index", "dc_member", "daily")
            selector = lambda entry, asset, root, scope: (root / f"{entry}-{scope['partition_key']}", [], [])
            for key, date_key in (("dc_daily", day), ("dc_index", day), ("dc_member", day),
                                  ("dc_member", "2026-12-02"), ("daily", day)):
                (root / f"{key}-{date_key}").touch()
            result = calculate(day, dict(zip(dataset_ids, dataset_ids)), root, query,
                               selector, lambda key, _: SimpleNamespace(asset_key=key))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["missing_partitions"], [{"dataset_id": "daily", "trade_date": "2026-12-02"}])
        self.assertEqual(query.call_count, 1)


if __name__ == "__main__":
    unittest.main()
