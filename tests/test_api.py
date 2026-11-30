"""HTTP 层测试（FastAPI TestClient）。运行：python3 -m unittest tests.test_api -v"""

import os
import tempfile
import unittest

from fastapi.testclient import TestClient

from app.daily import DailyJoinStore
from app.main import create_app

from tests.test_daily import single_gauge_days, switch_days


class ApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "archives.json")
        self.client = TestClient(create_app(DailyJoinStore(self.path)))

    def test_health_and_join_unchanged(self):
        self.assertEqual(self.client.get("/health").json(), {"status": "ok"})
        resp = self.client.post(
            "/api/v1/join",
            json={
                "start_utc": "2026-03-01T00:00:00Z",
                "hours": 6,
                "limit_mm": 500,
                "reference_gauge": "G1",
                "gauges": {
                    "G1": [1000, 1001, 1002, 1003, None, None],
                    "G2": [None, None, 502, 503, 504, 505],
                },
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "full")

    def test_daily_submit_get_correct_roundtrip(self):
        resp = self.client.post(
            "/api/v1/daily/archives", json=single_gauge_days("2026-04-01")
        )
        self.assertEqual(resp.status_code, 201, resp.text)
        body = resp.json()
        self.assertEqual(body["status"], "applied")
        self.assertEqual(body["version"], 1)
        self.assertEqual(body["crossing_level_mm"], 524)

        got = self.client.get("/api/v1/daily/archives/B-001")
        self.assertEqual(got.status_code, 200)
        self.assertEqual(got.json()["version"], 1)
        self.assertEqual(len(got.json()["daily"]), 2)

        corr = self.client.post(
            "/api/v1/daily/archives/B-001/corrections",
            json={
                "time_utc": "2026-04-02T00:00:00Z",
                "gauge": "G1",
                "reading_mm": 530,
            },
        )
        self.assertEqual(corr.status_code, 200, corr.text)
        self.assertEqual(corr.json()["version"], 2)
        self.assertEqual(corr.json()["crossing_level_mm"], 530)
        self.assertEqual(
            len(corr.json()["patch"]["applied_to"]), 2
        )

        v1 = self.client.get("/api/v1/daily/archives/B-001?version=1")
        self.assertEqual(v1.status_code, 200)
        self.assertEqual(v1.json()["crossing_level_mm"], 524)

        versions = self.client.get("/api/v1/daily/archives/B-001/versions")
        self.assertEqual(versions.json()["versions_count"], 2)

    def test_crossing_correction_that_breaks_agreement_is_rejected(self):
        # 两日交界处走不同表（前一日 G2、后一日 G1），单补 G2 会使水位不一致
        self.client.post("/api/v1/daily/archives", json=switch_days())
        resp = self.client.post(
            "/api/v1/daily/archives/A-001/corrections",
            json={
                "time_utc": "2026-03-02T00:00:00Z",
                "gauge": "G2",
                "reading_mm": 1025,
            },
        )
        self.assertEqual(resp.status_code, 409)
        body = resp.json()
        self.assertEqual(body["error"], "correction_failed")
        self.assertEqual(body["reason"], "crossing_level_mismatch")
        self.assertEqual(
            [s["level_mm"] for s in body["crossing_levels"]], [1525, 1024]
        )

    def test_daily_errors_have_codes_and_status(self):
        resp = self.client.post("/api/v1/daily/archives", json={"archive_id": "X"})
        self.assertEqual(resp.status_code, 422)
        self.assertEqual(resp.json()["error"], "validation_error")

        bad = switch_days()
        bad["current_day"]["gauges"]["G2"][0] += 1
        resp = self.client.post("/api/v1/daily/archives", json=bad)
        self.assertEqual(resp.status_code, 422)
        body = resp.json()
        self.assertEqual(body["error"], "boundary_readings_mismatch")
        self.assertEqual(
            body["boundary_mismatches"],
            [
                {
                    "gauge": "G2",
                    "previous_day_reading_mm": 524,
                    "current_day_reading_mm": 525,
                }
            ],
        )
        self.assertEqual(body["boundary_time_utc"], "2026-03-02T00:00:00Z")

        not_full = single_gauge_days()
        levels = not_full["current_day"]["gauges"]["G1"]
        not_full["current_day"]["gauges"]["G1"] = levels[:9] + [None] + levels[10:]
        resp = self.client.post("/api/v1/daily/archives", json=not_full)
        self.assertEqual(resp.status_code, 409)
        body = resp.json()
        self.assertEqual(body["error"], "daily_not_full")
        self.assertEqual(body["date"], "2026-04-02")
        self.assertEqual(body["first_unjoinable_utc"], "2026-04-02T09:00:00Z")

        self.assertEqual(
            self.client.get("/api/v1/daily/archives/nope").status_code, 404
        )

    def test_failed_correction_returns_409_and_keeps_archive(self):
        self.client.post("/api/v1/daily/archives", json=switch_days())
        resp = self.client.post(
            "/api/v1/daily/archives/A-001/corrections",
            json={
                "time_utc": "2026-03-01T08:00:00Z",
                "gauge": "G1",
                "reading_mm": 1200,
            },
        )
        self.assertEqual(resp.status_code, 409)
        body = resp.json()
        self.assertEqual(body["error"], "correction_failed")
        self.assertFalse(body["applied"])
        self.assertEqual(body["date"], "2026-03-01")
        self.assertEqual(body["first_unjoinable_utc"], "2026-03-01T09:00:00Z")
        latest = self.client.get("/api/v1/daily/archives/A-001").json()
        self.assertEqual(latest["version"], 1)


if __name__ == "__main__":
    unittest.main()
