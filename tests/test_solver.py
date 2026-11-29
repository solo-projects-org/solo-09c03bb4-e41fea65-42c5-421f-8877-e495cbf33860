"""核心接续逻辑的单元测试（仅依赖标准库，可直接用 unittest 运行）。

运行：python3 -m unittest tests.test_solver -v
"""

import random
import unittest

from app.solver import ValidationError, handle, join_series, validate_payload


def base_payload(**overrides):
    payload = {
        "start_utc": "2026-03-01T00:00:00Z",
        "hours": 6,
        "limit_mm": 500,
        "reference_gauge": "G1",
        "gauges": {
            "G1": [1000, 1001, 1002, 1003, None, None],
            "G2": [None, None, 502, 503, 504, 505],
        },
    }
    payload.update(overrides)
    return payload


def gauges_of(resp):
    return [row["gauge"] for row in resp["series"]]


def levels_of(resp):
    return [row["level_mm"] for row in resp["series"]]


def corrections_of(resp):
    return [row["correction_mm"] for row in resp["series"]]


class JoinSeriesTest(unittest.TestCase):
    def test_full_single_switch(self):
        resp = handle(base_payload())
        self.assertEqual(resp["status"], "full")
        self.assertEqual(resp["covered_hours"], 6)
        self.assertEqual(resp["switch_count"], 1)
        self.assertEqual(gauges_of(resp), ["G1", "G1", "G1", "G2", "G2", "G2"])
        self.assertEqual(corrections_of(resp), [0, 0, 0, 500, 500, 500])
        self.assertEqual(levels_of(resp), [1000, 1001, 1002, 1003, 1004, 1005])
        self.assertEqual(resp["series"][0]["time_utc"], "2026-03-01T00:00:00Z")
        self.assertEqual(resp["covered_until_utc"], "2026-03-01T05:00:00Z")
        # 每段累计修正都在上限内
        for c in corrections_of(resp):
            self.assertLessEqual(abs(c), 500)

    def test_limit_blocks_switch_partial(self):
        # 读数差 500 超过上限 400，无法换表，只能报到基准表最后一个整点
        resp = handle(base_payload(limit_mm=400))
        self.assertEqual(resp["status"], "partial")
        self.assertEqual(resp["covered_hours"], 4)
        self.assertEqual(resp["switch_count"], 0)
        self.assertEqual(resp["covered_until_utc"], "2026-03-01T03:00:00Z")
        self.assertIn("message", resp)

    def test_inconsistent_diff_blocks_switch(self):
        # 边界两个整点读数差不一致（500 vs 490），不允许换表
        resp = handle(base_payload(gauges={
            "G1": [1000, 1001, 1002, 1003, None, None],
            "G2": [None, None, 502, 513, 504, 505],
        }))
        self.assertEqual(resp["status"], "partial")
        self.assertEqual(resp["covered_hours"], 4)
        self.assertEqual(resp["switch_count"], 0)

    def test_two_switches_return_to_reference_zero(self):
        # G1 中间缺测一小时，G2 过渡后再换回 G1，累计修正回到 0
        resp = handle(base_payload(
            hours=8,
            limit_mm=400,
            gauges={
                "G1": [100, 101, 102, 103, None, 105, 106, 107],
                "G2": [None, None, 502, 503, 504, 505, 506, None],
            },
        ))
        self.assertEqual(resp["status"], "full")
        self.assertEqual(resp["switch_count"], 2)
        self.assertEqual(
            gauges_of(resp), ["G1", "G1", "G1", "G2", "G2", "G2", "G1", "G1"])
        self.assertEqual(
            corrections_of(resp), [0, 0, 0, -400, -400, -400, 0, 0])
        self.assertEqual(
            levels_of(resp), [100, 101, 102, 103, 104, 105, 106, 107])

    def test_zero_switch_when_reference_covers_all(self):
        # 基准表全时段有数，尽管换表合法，也应 0 次换表
        resp = handle(base_payload(
            hours=4,
            gauges={
                "G1": [100, 100, 100, 100],
                "G2": [-400, -400, -400, -400],
            },
        ))
        self.assertEqual(resp["status"], "full")
        self.assertEqual(resp["switch_count"], 0)
        self.assertEqual(gauges_of(resp), ["G1"] * 4)

    def test_partial_reports_latest_joinable_hour(self):
        resp = handle(base_payload(
            hours=4,
            gauges={"G1": [100, 101, None, None], "G2": [None, None, None, None]},
        ))
        self.assertEqual(resp["status"], "partial")
        self.assertEqual(resp["covered_hours"], 2)
        self.assertEqual(len(resp["series"]), 2)
        self.assertEqual(resp["covered_until_utc"], "2026-03-01T01:00:00Z")

    def test_correction_accumulates_and_limit_checked_each_segment(self):
        # 两次换表累计修正 800：上限 500 时第二次换表被拒，上限 800 时接通
        gauges = {
            "G1": [1000, 1001, 1002, 1003, None, None, None, None],
            "G2": [None, None, 602, 603, 604, 605, 606, None],
            "G3": [None, None, None, None, None, 205, 206, 207],
        }
        resp = handle(base_payload(hours=8, limit_mm=500, gauges=gauges))
        self.assertEqual(resp["status"], "partial")
        self.assertEqual(resp["covered_hours"], 7)
        self.assertEqual(resp["switch_count"], 1)

        resp = handle(base_payload(hours=8, limit_mm=800, gauges=gauges))
        self.assertEqual(resp["status"], "full")
        self.assertEqual(resp["switch_count"], 2)
        self.assertEqual(
            corrections_of(resp), [0, 0, 0, 400, 400, 400, 800, 800])
        self.assertEqual(
            levels_of(resp), [1000, 1001, 1002, 1003, 1004, 1005, 1006, 1007])

    def test_single_hour(self):
        resp = handle(base_payload(hours=1, gauges={"G1": [42]}))
        self.assertEqual(resp["status"], "full")
        self.assertEqual(resp["covered_hours"], 1)
        self.assertEqual(resp["switch_count"], 0)
        self.assertEqual(resp["series"][0]["level_mm"], 42)

    def test_max_48_hours(self):
        resp = handle(base_payload(hours=48, gauges={"G1": [1000] * 48}))
        self.assertEqual(resp["status"], "full")
        self.assertEqual(resp["covered_hours"], 48)
        self.assertEqual(resp["covered_until_utc"], "2026-03-02T23:00:00Z")

    def test_start_utc_offset_normalized(self):
        resp = handle(base_payload(
            start_utc="2026-03-01T08:00:00+08:00",
            hours=1,
            gauges={"G1": [7]},
        ))
        self.assertEqual(resp["series"][0]["time_utc"], "2026-03-01T00:00:00Z")


class ValidationTest(unittest.TestCase):
    def assert_invalid(self, payload):
        with self.assertRaises(ValidationError):
            validate_payload(payload)

    def test_payload_must_be_object(self):
        self.assert_invalid([1, 2, 3])

    def test_hours_range_and_type(self):
        self.assert_invalid(base_payload(hours=0))
        self.assert_invalid(base_payload(hours=49))
        self.assert_invalid(base_payload(hours="6"))
        self.assert_invalid(base_payload(hours=True))
        self.assert_invalid(base_payload(hours=6.0))

    def test_limit_range_and_type(self):
        self.assert_invalid(base_payload(limit_mm=-1))
        self.assert_invalid(base_payload(limit_mm=1001))
        self.assert_invalid(base_payload(limit_mm=1.5))
        self.assert_invalid(base_payload(limit_mm="500"))

    def test_gauge_count(self):
        self.assert_invalid(base_payload(gauges={}))
        too_many = {f"G{i}": [1] * 6 for i in range(7)}
        self.assert_invalid(base_payload(gauges=too_many, reference_gauge="G0"))

    def test_reading_arrays(self):
        # 长度必须等于 hours
        self.assert_invalid(base_payload(gauges={
            "G1": [1, 2, 3, 4, 5, 6], "G2": [1, 2]}))
        # 读数必须是整数或 null
        for bad in ("abc", 1.5, True, [1]):
            self.assert_invalid(base_payload(gauges={
                "G1": [1, bad, 3, 4, 5, 6], "G2": [None] * 6}))

    def test_reference_gauge(self):
        self.assert_invalid(base_payload(reference_gauge="GX"))
        self.assert_invalid(base_payload(reference_gauge=None))
        # 基准表首个整点必须有读数
        self.assert_invalid(base_payload(
            reference_gauge="G2",
            gauges={"G1": [1] * 6, "G2": [None, 2, 3, 4, 5, 6]},
        ))

    def test_start_utc(self):
        self.assert_invalid(base_payload(start_utc="not-a-time"))
        self.assert_invalid(base_payload(start_utc="2026-03-01 00:00:00"))  # 无时区
        self.assert_invalid(base_payload(start_utc="2026-03-01T00:30:00Z"))  # 非整点
        self.assert_invalid(base_payload(start_utc=123))


def brute_force(readings, reference, hours, limit_mm):
    """独立实现的穷举搜索，用于交叉验证 DP 结果。"""
    names = sorted(readings)
    best = {"hour": 0, "switches": 0}

    def rec(t, gauge, corr, switches):
        if t > best["hour"] or (t == best["hour"] and switches < best["switches"]):
            best["hour"] = t
            best["switches"] = switches
        if t == hours - 1:
            return
        r0, r1 = readings[gauge][t], readings[gauge][t + 1]
        if r1 is not None:
            rec(t + 1, gauge, corr, switches)
        if r0 is None or r1 is None:
            return
        for other in names:
            if other == gauge:
                continue
            q0, q1 = readings[other][t], readings[other][t + 1]
            if q0 is None or q1 is None or r0 - q0 != r1 - q1:
                continue
            corr2 = corr + (r0 - q0)
            if abs(corr2) <= limit_mm:
                rec(t + 1, other, corr2, switches + 1)

    rec(0, reference, 0, 0)
    return best


class CrossCheckTest(unittest.TestCase):
    """随机小案例：DP 结果须与穷举最优解一致（覆盖长度、换表次数）。"""

    def test_against_brute_force(self):
        rng = random.Random(20261129)
        for case in range(300):
            hours = rng.randint(1, 6)
            n_gauges = rng.randint(1, 3)
            names = [f"G{i}" for i in range(n_gauges)]
            readings = {
                g: [rng.randint(0, 20) if rng.random() < 0.7 else None
                    for _ in range(hours)]
                for g in names
            }
            reference = rng.choice(names)
            readings[reference][0] = rng.randint(0, 20)  # 保证基准表首点有数
            limit_mm = rng.randint(0, 10)

            got = join_series(readings, reference, hours, limit_mm)
            want = brute_force(readings, reference, hours, limit_mm)

            self.assertEqual(len(got["path"]), want["hour"] + 1,
                             msg=f"case {case}: 覆盖长度不一致")
            self.assertEqual(got["switches"], want["switches"],
                             msg=f"case {case}: 换表次数不一致")
            # 路径自身合法：修正不超限、换表次数与路径一致、读数非缺测
            path = got["path"]
            self.assertEqual(path[0], (reference, 0))
            changes = sum(1 for a, b in zip(path, path[1:]) if a[0] != b[0])
            self.assertEqual(changes, got["switches"])
            for i, (g, c) in enumerate(path):
                self.assertLessEqual(abs(c), limit_mm)
                self.assertIsNotNone(readings[g][i])


if __name__ == "__main__":
    unittest.main()
