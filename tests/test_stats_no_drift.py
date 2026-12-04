# -*- coding: utf-8 -*-
"""守住一条规矩：README 里不许手写"会漂移的数字"。

这条测试的存在理由：
2026-12-04 发现 README 里手抄的"102 条候选 / 9105 行日志 / 438 条报错"
在几天后全错了——因为设备一直在写，而 README 不会自己改。
后来把这些数字收进 data/stats.json（由 analysis/stats.py 生成）。

但"以后别再手写"这件事，光写在文档里没人记得住。所以做成断言：
README 里一旦出现这类硬编码数字，测试就红。
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
STATS = ROOT / "data" / "stats.json"

# 这些模式出现在 README 里 = 有人又开始手抄会变的数字了
DRIFT_PATTERNS = [
    (r"\d{4,5}\s*行", "行数（会随设备运行增长）"),
    (r"\d+\s*条候选", "候选条数（会随设备运行增长）"),
    (r"[ABC]\s*\d+\s*条", "分级条数（会随设备运行增长）"),
    (r"\d{3,4}\s*条[^，。]{0,6}报错", "报错条数（会随设备运行增长）"),
]


class TestNoDriftingNumbers(unittest.TestCase):
    def test_readme_has_no_hardcoded_stats(self):
        text = README.read_text(encoding="utf-8")
        hits = []
        for pat, why in DRIFT_PATTERNS:
            for m in re.finditer(pat, text):
                snippet = text[max(0, m.start() - 20):m.end() + 10].replace("\n", " ")
                hits.append("%s → %r" % (why, snippet))
        self.assertEqual(hits, [], "README 里出现了会漂移的硬编码数字，请改成引用 data/stats.json：\n" + "\n".join(hits))

    def test_stats_json_exists_and_is_parseable(self):
        self.assertTrue(STATS.is_file(), "data/stats.json 不存在，先跑 python analysis/stats.py")
        import json
        d = json.loads(STATS.read_text(encoding="utf-8"))
        for key in ("generated_at", "synthetic", "real"):
            self.assertIn(key, d, "stats.json 缺字段 %s" % key)

    def test_stats_matches_source_csv(self):
        """stats.json 里的硬复位条数，必须和 resets_real.csv 的实际行数一致。"""
        import csv
        import json

        resets = ROOT / "data" / "real" / "resets_real.csv"
        if not resets.is_file():
            self.skipTest("没有真实数据（data/real/ 未生成），跳过")
        with open(resets, encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        actual = max(0, len(rows) - 1)
        d = json.loads(STATS.read_text(encoding="utf-8"))
        self.assertEqual(d["real"]["hard_resets"], actual,
                         "stats.json 与 resets_real.csv 不一致，重跑 analysis/stats.py")


if __name__ == "__main__":
    unittest.main(verbosity=2)
