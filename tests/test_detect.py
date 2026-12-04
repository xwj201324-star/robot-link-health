# -*- coding: utf-8 -*-
"""把两个"手工跑出来"的结论钉住：别人改一行代码，这里会立刻红。

零依赖，只用标准库 unittest：
    python -m unittest discover -s tests -v
    python tests\\test_detect.py

为什么要有它：
README 里那两条结论（α 不影响提前量、z=3 时 2/2 检出且提前量约 8 秒）当初是手动
跑 report.py 看输出得来的。开源之后别人动 episodes_at 或 evaluate，
没有测试就没人知道结论还成不成立——包括我自己。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "analysis"))

import report  # noqa: E402


class TestEpisodes(unittest.TestCase):
    """episodes_at 的合并逻辑：这是"提前量"能不能算对的地基。"""

    def test_merge_within_gap(self):
        # 两个异常点间隔 1 秒（< 5 秒合并窗口）→ 应算同一个事件
        series = [(0, 1.0), (1000, 2.0), (2000, 3.0)]
        z = [1.0, 4.0, 5.0]
        eps = report.episodes_at(series, z, 3.0)
        self.assertEqual(len(eps), 1)
        self.assertEqual(eps[0][0], 1000)   # 首次越过阈值
        self.assertEqual(eps[0][1], 2000)   # 最后一次
        self.assertEqual(eps[0][2], 5.0)    # 峰值 z

    def test_split_when_gap_exceeds_window(self):
        # 间隔超过合并窗口 → 必须是两个事件，否则提前量会被算得虚高
        far = report.MERGE_GAP_MS + 5000
        series = [(0, 1.0), (far, 2.0)]
        z = [5.0, 5.0]
        eps = report.episodes_at(series, z, 3.0)
        self.assertEqual(len(eps), 2, "超过合并窗口必须拆成两个事件")

    def test_threshold_is_strict(self):
        # z 恰好等于阈值不算异常（代码里是 > 不是 >=）
        series = [(0, 1.0)]
        z = [3.0]
        self.assertEqual(report.episodes_at(series, z, 3.0), [])

    def test_rising_tail_merges_once(self):
        # 一路抬高（典型前兆形态）只应产生 1 个事件，且起点是第一次越线处
        series = [(i * 500, 1.0) for i in range(8)]
        z = [0.5, 0.8, 1.2, 3.5, 4.2, 5.0, 6.1, 7.0]
        eps = report.episodes_at(series, z, 3.0)
        self.assertEqual(len(eps), 1)
        self.assertEqual(eps[0][0], 1500)


class TestPipelineOnShippedData(unittest.TestCase):
    """用仓库里那份合成数据跑通，把 README 里的两个结论钉成断言。"""

    @classmethod
    def setUpClass(cls):
        ev, tl, meta = report.load_all()
        cls.meta = meta
        cls.sess = report.build_sessions(ev, tl)

    def test_session_and_fault_counts(self):
        self.assertEqual(len(self.sess), 3, "合成数据应是 3 个会话")
        m = report.evaluate(self.sess, report.Z_DEFAULT)
        self.assertEqual(m["n_fault"], 2, "合成数据应是 2 个故障")

    def test_default_threshold_detects_all(self):
        # 结论：z=3 时 2/2 检出。这是"流程能跑"的证据，不是能力指标——
        # 真实样本 n=1，任何百分比都不该往能力上解释（见 README 第七节第 5 条）
        m = report.evaluate(self.sess, report.Z_DEFAULT)
        self.assertEqual(m["n_hit"], m["n_fault"])

    def test_lead_time_is_pinned(self):
        # 结论：z=3 下平均提前量 8 秒。改动了采样或合并窗口，这条会红
        m = report.evaluate(self.sess, report.Z_DEFAULT)
        self.assertEqual(round(m["lead_mean"]), 8)

    def test_alpha_does_not_change_lead(self):
        # README 结论 1：α 从 0.03 扫到 0.20，提前量不变（z 分数做了归一化）
        leads = []
        ev, tl, _ = report.load_all()
        for alpha in (0.03, 0.20):
            report.ALPHA = alpha
            sess = report.build_sessions(ev, tl)
            leads.append(round(report.evaluate(sess, report.Z_DEFAULT)["lead_mean"]))
        report.ALPHA = 0.2      # 还原，避免影响其它用例
        self.assertEqual(leads[0], leads[1], "α 不应改变提前量：%s" % leads)


if __name__ == "__main__":
    unittest.main(verbosity=2)
