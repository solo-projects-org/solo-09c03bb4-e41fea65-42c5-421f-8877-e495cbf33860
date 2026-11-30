"""日均联编核心逻辑测试（纯标准库）。运行：python3 -m unittest tests.test_daily -v"""

import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from fractions import Fraction

from app.daily import (
    ArchiveError,
    DailyJoinStore,
    compute_day_levels,
    validate_daily_payload,
)
from app.solver import ValidationError


def expected_daily_tenths(levels):
    """独立算式：24 个小时均值的平均，Half-Up 到 0.1 mm。"""
    hourly = [Fraction(levels[i] + levels[i + 1], 2) for i in range(24)]
    tenths = sum(hourly) / 24 * 10
    return int(tenths + Fraction(1, 2))


def _next_day(text):
    d = datetime.strptime(text, "%Y-%m-%d") + timedelta(days=1)
    return d.strftime("%Y-%m-%d")


def _payload(archive_id, section, date, prev_gauges, cur_gauges, limit_mm=500):
    return {
        "archive_id": archive_id,
        "section": section,
        "date": date,
        "previous_day": {
            "start_utc": f"{date}T00:00:00Z",
            "hours": 25,
            "limit_mm": limit_mm,
            "reference_gauge": "G1",
            "gauges": prev_gauges,
        },
        "current_day": {
            "start_utc": _next_day(date) + "T00:00:00Z",
            "hours": 25,
            "limit_mm": limit_mm,
            "reference_gauge": "G1",
            "gauges": cur_gauges,
        },
    }


def single_gauge_days(start="2026-04-01", base=500, archive_id="B-001"):
    """无换表的单表两日。"""
    prev_levels = [base + i for i in range(25)]
    cur_levels = [base + 24 + i for i in range(25)]
    return _payload(archive_id, "S2", start, {"G1": prev_levels}, {"G1": cur_levels})


def switch_days(date="2026-03-01", archive_id="A-001"):
    """G1 覆盖 0~8（及隔离的 24 点），G2 自 7 点起接续；唯一换表边界 7→8。

    交界处 G1[24] == 次日 G1[0]，G2[24] == 次日 G2[0]。
    """
    prev_levels = [1000 + i for i in range(25)]
    cur_levels = [1024 + i for i in range(25)]

    prev_g1 = [prev_levels[i] if i <= 8 else None for i in range(25)]
    prev_g1[24] = prev_levels[24]
    prev_g2 = [None] * 25
    for i in range(7, 25):
        prev_g2[i] = prev_levels[i] - 500

    cur_g1 = [cur_levels[i] if i <= 8 else None for i in range(25)]
    cur_g1[24] = cur_levels[24]
    cur_g2 = [None] * 25
    cur_g2[0] = prev_g2[24]  # 交界原始读数一致
    for i in range(7, 25):
        cur_g2[i] = cur_levels[i] - 500

    return _payload(
        archive_id, "S1", date, {"G1": prev_g1, "G2": prev_g2}, {"G1": cur_g1, "G2": cur_g2}
    )


class TempStore(unittest.TestCase):
    def make_store(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = tmp.name
        return DailyJoinStore(os.path.join(tmp.name, "archives.json"))


class SubmitTest(TempStore):
    def test_full_two_days_apply_together(self):
        store = self.make_store()
        resp = store.submit(switch_days())
        self.assertEqual(resp["status"], "applied")
        self.assertEqual(resp["archive_id"], "A-001")
        self.assertEqual(resp["version"], 1)
        self.assertEqual(resp["date"], "2026-03-01")
        self.assertEqual(resp["crossing_time_utc"], "2026-03-02T00:00:00Z")
        self.assertEqual(resp["crossing_level_mm"], 1024)
        self.assertEqual(
            [d["date"] for d in resp["daily"]], ["2026-03-01", "2026-03-02"]
        )
        prev_levels = [1000 + i for i in range(25)]
        cur_levels = [1024 + i for i in range(25)]
        for d, levels in zip(resp["daily"], (prev_levels, cur_levels)):
            self.assertEqual(len(d["hourly"]), 24)
            self.assertEqual(
                d["daily_mean_level_tenth_mm"], expected_daily_tenths(levels)
            )
            for i in range(24):
                self.assertEqual(
                    d["hourly"][i]["mean_level_tenth_mm"],
                    (levels[i] + levels[i + 1]) * 5,
                )
            self.assertEqual(d["hourly"][-1]["end_utc"], d["window_end_utc"])
        for s in resp["series"]:
            self.assertEqual(len(s["points"]), 25)
        # 两日交界为同一整点、同一水位（次日零点）
        prev_last = resp["series"][0]["points"][24]
        cur_first = resp["series"][1]["points"][0]
        self.assertEqual(prev_last["time_utc"], "2026-03-02T00:00:00Z")
        self.assertEqual(prev_last["time_utc"], cur_first["time_utc"])
        self.assertEqual(prev_last["level_mm"], cur_first["level_mm"])
        self.assertEqual(resp["crossing_levels"][0]["level_mm"], 1024)
        self.assertEqual(resp["crossing_levels"][1]["level_mm"], 1024)
        # 前一日确实发生了 G1 -> G2 换表
        gauges = {p["gauge"] for p in resp["series"][0]["points"]}
        self.assertEqual(gauges, {"G1", "G2"})

    def test_not_full_reports_date_and_first_missing_hour(self):
        store = self.make_store()
        payload = single_gauge_days("2026-05-01")
        levels = payload["current_day"]["gauges"]["G1"]
        payload["current_day"]["gauges"]["G1"] = (
            levels[:11] + [None] * 4 + levels[15:]
        )
        with self.assertRaises(ArchiveError) as ctx:
            store.submit(payload)
        exc = ctx.exception
        self.assertEqual(exc.code, "daily_not_full")
        self.assertEqual(exc.status, 409)
        self.assertEqual(exc.detail["date"], "2026-05-02")
        self.assertEqual(exc.detail["covered_hours"], 11)
        self.assertEqual(
            exc.detail["first_unjoinable_utc"], "2026-05-02T11:00:00Z"
        )
        self.assertIn("2026-05-02", exc.message)
        self.assertIn("2026-05-02T11:00:00Z", exc.message)
        with self.assertRaises(ArchiveError) as ctx2:
            store.get("B-001")
        self.assertEqual(ctx2.exception.code, "archive_not_found")

    def test_crossing_level_mismatch_rejected(self):
        # 两日交界各表原始读数一致，但两日接续口径在该点算出不同水位：
        # 前一日经 G1->G2->G3->G4 三次换表累计修正 +700，交界水位 324+700=1024；
        # 后一日从 G1 起接（修正 0），同一原始读数 324 -> 水位 324。
        levels = [1000 + i for i in range(25)]
        prev_g1 = [levels[i] if i <= 5 else None for i in range(25)]
        prev_g1[24] = 324  # 交界处原始读数，与后一日 G1[0] 一致
        prev_g2 = [levels[i] - 300 if 4 <= i <= 13 else None for i in range(25)]
        prev_g3 = [levels[i] - 500 if 12 <= i <= 21 else None for i in range(25)]
        prev_g4 = [levels[i] - 700 if 20 <= i <= 24 else None for i in range(25)]

        cur_g1 = [324] + [1000 + i for i in range(1, 25)]
        cur_g2 = [None] * 25
        cur_g3 = [None] * 25
        cur_g4 = [324] + [None] * 24
        payload = _payload(
            "C-001",
            "S3",
            "2026-03-01",
            {"G1": prev_g1, "G2": prev_g2, "G3": prev_g3, "G4": prev_g4},
            {"G1": cur_g1, "G2": cur_g2, "G3": cur_g3, "G4": cur_g4},
            limit_mm=1000,
        )
        store = self.make_store()
        with self.assertRaises(ArchiveError) as ctx:
            store.submit(payload)
        exc = ctx.exception
        self.assertEqual(exc.code, "crossing_level_mismatch")
        self.assertEqual(exc.detail["crossing_time_utc"], "2026-03-02T00:00:00Z")
        sides = exc.detail["crossing_levels"]
        self.assertEqual([s["date"] for s in sides], ["2026-03-01", "2026-03-02"])
        self.assertEqual([s["level_mm"] for s in sides], [1024, 324])
        self.assertIn("1024", exc.message)
        self.assertIn("324", exc.message)
        # 未入档
        with self.assertRaises(ArchiveError) as ctx2:
            store.get("C-001")
        self.assertEqual(ctx2.exception.code, "archive_not_found")

    def test_junction_raw_readings_must_match(self):
        payload = switch_days()
        payload["current_day"]["gauges"]["G2"][0] += 1
        with self.assertRaises(ValidationError) as ctx:
            validate_daily_payload(payload)
        self.assertIn("原始读数须一致", str(ctx.exception))

    def test_shared_tables_reference_and_window(self):
        payload = switch_days()
        payload["current_day"]["reference_gauge"] = "G2"
        with self.assertRaises(ValidationError):
            validate_daily_payload(payload)

        payload = switch_days()
        payload["current_day"]["gauges"].pop("G2")
        with self.assertRaises(ValidationError):
            validate_daily_payload(payload)

        payload = switch_days()
        payload["current_day"]["hours"] = 24
        with self.assertRaises(ValidationError):
            validate_daily_payload(payload)

        payload = switch_days()
        payload["current_day"]["start_utc"] = "2026-03-02T01:00:00Z"
        with self.assertRaises(ValidationError):
            validate_daily_payload(payload)

        payload = switch_days()
        payload["current_day"]["start_utc"] = "2026-03-03T00:00:00Z"
        with self.assertRaises(ValidationError):
            validate_daily_payload(payload)

        payload = switch_days()
        payload["date"] = "2026-02-30"
        with self.assertRaises(ValidationError):
            validate_daily_payload(payload)


class CorrectionTest(TempStore):
    def test_correction_creates_new_version_and_history_kept(self):
        store = self.make_store()
        first = store.submit(single_gauge_days())
        second = store.correct(
            "B-001",
            {"time_utc": "2026-04-01T02:00:00Z", "gauge": "G1", "reading_mm": 505},
        )
        self.assertEqual(second["version"], 2)
        self.assertEqual(second["kind"], "correction")
        self.assertEqual(second["patch"]["previous_reading_mm"], 502)
        self.assertEqual(second["patch"]["reading_mm"], 505)

        latest = store.get("B-001")
        self.assertEqual(
            latest["config"]["pair"]["previous_day"]["readings"]["G1"][2], 505
        )
        self.assertEqual(latest["version"], 2)
        old = store.get("B-001", version=1)
        self.assertEqual(
            old["config"]["pair"]["previous_day"]["readings"]["G1"][2], 502
        )
        self.assertEqual(
            old["daily"][0]["daily_mean_level_tenth_mm"],
            first["daily"][0]["daily_mean_level_tenth_mm"],
        )
        listing = store.list_versions("B-001")
        self.assertEqual(listing["versions_count"], 2)
        self.assertEqual([v["version"] for v in listing["versions"]], [1, 2])

    def test_crossing_correction_applies_to_both_days(self):
        store = self.make_store()
        store.submit(single_gauge_days())
        resp = store.correct(
            "B-001",
            {"time_utc": "2026-04-02T00:00:00Z", "gauge": "G1", "reading_mm": 530},
        )
        self.assertEqual(resp["crossing_level_mm"], 530)
        pair = resp["config"]["pair"]
        self.assertEqual(pair["previous_day"]["readings"]["G1"][24], 530)
        self.assertEqual(pair["current_day"]["readings"]["G1"][0], 530)
        applied = resp["patch"]["applied_to"]
        self.assertEqual(
            {(a["target"], a["hour_index"]) for a in applied},
            {("previous_day", 24), ("current_day", 0)},
        )
        # 前一日末小时 / 后一日首小时两端水位随之改变
        self.assertEqual(
            resp["daily"][0]["hourly"][-1]["mean_level_tenth_mm"], (523 + 530) * 5
        )
        self.assertEqual(
            resp["daily"][1]["hourly"][0]["mean_level_tenth_mm"], (530 + 525) * 5
        )

    def test_failed_correction_keeps_previous_archive(self):
        store = self.make_store()
        store.submit(switch_days())
        # 改坏唯一换表边界的交界读数，使接续在 08:00 之后断开
        with self.assertRaises(ArchiveError) as ctx:
            store.correct(
                "A-001",
                {"time_utc": "2026-03-01T08:00:00Z", "gauge": "G1", "reading_mm": 1200},
            )
        exc = ctx.exception
        self.assertEqual(exc.code, "correction_failed")
        self.assertFalse(exc.detail["applied"])
        self.assertEqual(exc.detail["date"], "2026-03-01")
        self.assertEqual(
            exc.detail["first_unjoinable_utc"], "2026-03-01T09:00:00Z"
        )
        self.assertEqual(exc.detail["previous_version"], 1)
        latest = store.get("A-001")
        self.assertEqual(latest["version"], 1)
        self.assertEqual(
            latest["config"]["pair"]["previous_day"]["readings"]["G1"][8], 1008
        )
        self.assertEqual(store.list_versions("A-001")["versions_count"], 1)

    def test_other_archives_unaffected_by_failure(self):
        store = self.make_store()
        store.submit(switch_days())
        store.submit(single_gauge_days())
        with self.assertRaises(ArchiveError):
            store.correct(
                "A-001",
                {"time_utc": "2026-03-01T08:00:00Z", "gauge": "G1", "reading_mm": 1200},
            )
        resp = store.correct(
            "B-001",
            {"time_utc": "2026-04-01T02:00:00Z", "gauge": "G1", "reading_mm": 777},
        )
        self.assertEqual(resp["version"], 2)
        self.assertEqual(
            resp["config"]["pair"]["previous_day"]["readings"]["G1"][2], 777
        )

    def test_version_conflict(self):
        store = self.make_store()
        store.submit(single_gauge_days())
        store.correct(
            "B-001",
            {
                "time_utc": "2026-04-01T01:00:00Z",
                "gauge": "G1",
                "reading_mm": 501,
                "expected_version": 1,
            },
        )
        with self.assertRaises(ArchiveError) as ctx:
            store.correct(
                "B-001",
                {
                    "time_utc": "2026-04-01T02:00:00Z",
                    "gauge": "G1",
                    "reading_mm": 502,
                    "expected_version": 1,
                },
            )
        self.assertEqual(ctx.exception.code, "version_conflict")
        self.assertEqual(ctx.exception.status, 409)

    def test_correction_validation(self):
        store = self.make_store()
        store.submit(single_gauge_days())
        bad = [
            {"time_utc": "2026-04-01T00:30:00Z", "gauge": "G1", "reading_mm": 1},
            {"time_utc": "2026-03-31T00:00:00Z", "gauge": "G1", "reading_mm": 1},
            {"time_utc": "2026-04-01T00:00:00Z", "gauge": "GX", "reading_mm": 1},
            {"time_utc": "2026-04-01T00:00:00Z", "gauge": "G1", "reading_mm": 1.5},
        ]
        for payload in bad:
            with self.assertRaises(ArchiveError) as ctx:
                store.correct("B-001", payload)
            self.assertEqual(ctx.exception.status, 422)
        # 后一日窗口独有的整点也可补正（2026-04-02T10:00Z）
        ok = store.correct(
            "B-001",
            {"time_utc": "2026-04-02T10:00:00Z", "gauge": "G1", "reading_mm": 999},
        )
        self.assertEqual(ok["config"]["pair"]["current_day"]["readings"]["G1"][10], 999)

    def test_concurrent_corrections_include_both(self):
        store = self.make_store()
        store.submit(single_gauge_days())
        barrier = threading.Barrier(2)
        errors = []

        def worker(time_utc, reading):
            barrier.wait()
            try:
                store.correct(
                    "B-001",
                    {"time_utc": time_utc, "gauge": "G1", "reading_mm": reading},
                )
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=("2026-04-01T01:00:00Z", 1111)),
            threading.Thread(target=worker, args=("2026-04-01T03:00:00Z", 1333)),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        latest = store.get("B-001")
        self.assertEqual(latest["version"], 3)
        readings = latest["config"]["pair"]["previous_day"]["readings"]["G1"]
        self.assertEqual(readings[1], 1111)
        self.assertEqual(readings[3], 1333)

    def test_persistence_across_restart(self):
        store = self.make_store()
        store.submit(switch_days())
        store.correct(
            "A-001",
            {"time_utc": "2026-03-01T02:00:00Z", "gauge": "G1", "reading_mm": 1050},
        )
        reopened = DailyJoinStore(os.path.join(self.directory, "archives.json"))
        resp = reopened.get("A-001")
        self.assertEqual(resp["version"], 2)
        self.assertEqual(
            resp["config"]["pair"]["previous_day"]["readings"]["G1"][2], 1050
        )
        self.assertEqual(resp["crossing_level_mm"], 1024)
        self.assertEqual(resp["daily"][0]["date"], "2026-03-01")
        self.assertEqual(resp["daily"][1]["date"], "2026-03-02")
        self.assertEqual(reopened.list_versions("A-001")["versions_count"], 2)


class ComputeLevelsTest(unittest.TestCase):
    def _rows(self, levels):
        return [
            {"hour_index": i, "time_utc": f"T{i:02d}", "level_mm": level}
            for i, level in enumerate(levels)
        ]

    def test_hourly_and_daily_math(self):
        levels = [100, 101, 104, 108] + [110] * 21
        out = compute_day_levels(self._rows(levels))
        self.assertEqual(len(out["hourly"]), 24)
        self.assertEqual(out["hourly"][0]["mean_level_tenth_mm"], (100 + 101) * 5)
        self.assertEqual(out["hourly"][1]["mean_level_tenth_mm"], (101 + 104) * 5)
        self.assertEqual(
            out["daily_mean_level_tenth_mm"], expected_daily_tenths(levels)
        )
        self.assertEqual(
            out["daily_mean_level_mm"], out["daily_mean_level_tenth_mm"] / 10
        )

    def test_rounding_half_up(self):
        levels = [0, 1] * 12 + [0]
        out = compute_day_levels(self._rows(levels))
        self.assertEqual(
            out["daily_mean_level_tenth_mm"], expected_daily_tenths(levels)
        )


if __name__ == "__main__":
    unittest.main()
