#!/usr/bin/env python3
"""Unit tests for PVUV hybrid VPS client, report.py PVUV mode, and ops.py snapshot handling."""
from __future__ import annotations

from datetime import date, datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent


def load_mod(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


pvuv = load_mod("pvuv_client_under_test", "pvuv_client.py")
report_mod = load_mod("report_under_test", "report.py")
ops_mod = load_mod("ops_under_test", "ops.py")


class InMemoryPvuvClient(pvuv.PvuvClient):
    """Real SQLite-backed PvuvClient matching the production PVUV VPS schema."""

    def __init__(self, conn: sqlite3.Connection):
        self.api_host = "stats-api.plugxai.com"
        self.sql_token = "test-token"
        self._base = "https://stats-api.plugxai.com"
        self._sites_cache = None
        self._tables_cache = None
        self.conn = conn

    def sql(self, query: str, params: list | None = None, limit: int = 5000) -> list[dict]:
        cur = self.conn.execute(query, params or [])
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchmany(limit)
        return [dict(zip(cols, r)) for r in rows]


def make_schema(conn: sqlite3.Connection, months=("202612",)):
    conn.execute(
        """CREATE TABLE sites (
            site_id TEXT PRIMARY KEY, name TEXT, allowed_domains TEXT, status TEXT, created_at INTEGER
        )"""
    )
    conn.execute(
        """CREATE TABLE sessions (
            site_id TEXT, session_id TEXT, visitor_id TEXT, started_at INTEGER, last_pageview_at INTEGER,
            duration_ms INTEGER, is_bounce INTEGER, channel TEXT, verdict TEXT
        )"""
    )
    for ym in months:
        conn.execute(
            f"""CREATE TABLE events_{ym} (
                site_id TEXT, ts INTEGER, visitor_id TEXT, session_id TEXT, event TEXT,
                path TEXT, ref_domain TEXT, country TEXT, verdict TEXT
            )"""
        )
    conn.commit()


class TestPvuvClientAndReport(unittest.TestCase):
    def test_env_url_and_https_enforcement(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "none.env"
            with mock.patch.dict(os.environ, {"PVUV_API_URL": "https://stats-api.example.com", "PVUV_SQL_TOKEN": "tok"}, clear=True):
                self.assertTrue(pvuv.pvuv_configured(missing))
                c = pvuv.PvuvClient(env_path=missing)
                self.assertEqual(c._base, "https://stats-api.example.com")
            with mock.patch.dict(os.environ, {"PVUV_API_URL": "http://stats-api.example.com", "PVUV_SQL_TOKEN": "tok"}, clear=True):
                with self.assertRaises(ValueError):
                    pvuv.PvuvClient(env_path=missing)
            # Loopback http is allowed for local tests
            self.assertEqual(pvuv.normalize_api_base("http://127.0.0.1:3400"), "http://127.0.0.1:3400")

    def test_daily_timezone_shanghai_and_dst_buckets(self):
        conn = sqlite3.connect(":memory:")
        make_schema(conn, ("202611", "202612"))
        conn.execute("INSERT INTO sites VALUES ('s1','Demo','[\"demo.com\"]','active',1)")
        # 2026-12-01 00:30 Asia/Shanghai == 2026-11-30 16:30 UTC
        ts_sh = int(datetime(2026, 11, 30, 16, 30, tzinfo=timezone.utc).timestamp() * 1000)
        conn.execute("INSERT INTO events_202611 VALUES ('s1', ?, 'v1', 'sess1', 'pageview', '/', 'google.com', 'CN', 'clean')", (ts_sh,))
        conn.execute("INSERT INTO sessions VALUES ('s1', 'sess1', 'v1', ?, ?, 0, 1, 'organic_search', 'clean')", (ts_sh, ts_sh))
        conn.commit()

        client = InMemoryPvuvClient(conn)
        start_ms, end_ms = report_mod.date_range(None, "2026-12-01", "2026-12-01", zone=report_mod.zone_for("Asia/Shanghai"))
        rep = report_mod.build_pvuv_report(client, {"id": "s1", "name": "Demo", "domain": "demo.com"}, start_ms, end_ms, daily=True, tz_name="Asia/Shanghai")
        self.assertEqual(rep["backend"], "pvuv")
        self.assertEqual(rep["daily"], [{"date": "2026-12-01", "pageviews": 1, "visits": 1}])
        self.assertTrue(report_mod.render(rep).startswith("PVUV report: Demo (demo.com)"))

    def test_cross_midnight_session_consistent_denominator(self):
        conn = sqlite3.connect(":memory:")
        make_schema(conn, ("202612",))
        conn.execute("INSERT INTO sites VALUES ('s1','Demo','[\"demo.com\"]','active',1)")
        # Session 1 started Dec 1 23:55 UTC, has pageview on Dec 2 00:05 UTC (not started on Dec 2)
        t_dec1 = int(datetime(2026, 12, 1, 23, 55, tzinfo=timezone.utc).timestamp() * 1000)
        t_dec2_a = int(datetime(2026, 12, 2, 0, 5, tzinfo=timezone.utc).timestamp() * 1000)
        t_dec2_b = int(datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
        conn.execute("INSERT INTO events_202612 VALUES ('s1', ?, 'v1', 'sess1', 'pageview', '/a', '', 'US', 'clean')", (t_dec1,))
        conn.execute("INSERT INTO events_202612 VALUES ('s1', ?, 'v1', 'sess1', 'pageview', '/b', '', 'US', 'clean')", (t_dec2_a,))
        conn.execute("INSERT INTO events_202612 VALUES ('s1', ?, 'v2', 'sess2', 'pageview', '/c', '', 'US', 'clean')", (t_dec2_b,))
        conn.execute("INSERT INTO sessions VALUES ('s1', 'sess1', 'v1', ?, ?, 600000, 0, 'direct', 'clean')", (t_dec1, t_dec2_a))
        conn.execute("INSERT INTO sessions VALUES ('s1', 'sess2', 'v2', ?, ?, 60000, 1, 'direct', 'clean')", (t_dec2_b, t_dec2_b))
        conn.commit()

        client = InMemoryPvuvClient(conn)
        start_ms, end_ms = report_mod.date_range(None, "2026-12-02", "2026-12-02", zone=report_mod.zone_for("UTC"))
        rep = report_mod.build_pvuv_report(client, {"id": "s1", "name": "Demo", "domain": "demo.com"}, start_ms, end_ms)
        # Dec 2 saw 2 visits (sess1 + sess2), but only 1 session started on Dec 2 (sess2: bounce=1, duration=60s)
        self.assertEqual(rep["totals"]["visits"], 2)
        self.assertEqual(rep["totals"]["bounce_rate"], 1.0)
        self.assertEqual(rep["totals"]["avg_visit_seconds"], 60)

    def test_ops_snapshot_replace_and_missing_partition(self):
        conn = sqlite3.connect(":memory:")
        # Only 202612 exists; 202611 is missing (unknown)
        make_schema(conn, ("202612",))
        conn.execute("INSERT INTO sites VALUES ('s1','Demo','[\"demo.com\"]','active',1)")
        ts_dec2 = int(datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
        conn.execute("INSERT INTO events_202612 VALUES ('s1', ?, 'v1', 'sess1', 'pageview', '/', '', 'US', 'clean')", (ts_dec2,))
        conn.commit()

        src = pvuv.PvuvSource(InMemoryPvuvClient(conn))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_con = ops_mod.db(root)
            # Pre-existing stale metrics from Umami: Nov 30 (missing partition -> keep), Dec 1 (0 events -> overwrite), Dec 2 (stale purchase -> clear)
            ops_mod.upsert(db_con, "demo.com", "2026-11-30", "umami", {"pageviews": 99})
            ops_mod.upsert(db_con, "demo.com", "2026-12-01", "umami", {"pageviews": 50, "event:purchase": 2})
            ops_mod.upsert(db_con, "demo.com", "2026-12-02", "umami", {"pageviews": 10, "event:purchase": 5})
            db_con.commit()
            db_con.close()

            portfolio = {"sites": [{"domain": "demo.com"}]}
            ops_mod.collect(root, portfolio, {"umami": src}, days=2, today=date(2026, 12, 2), log=lambda _: None)

            db_con = ops_mod.db(root)
            rows = db_con.execute("SELECT day, metric, value FROM metrics WHERE site='demo.com' ORDER BY day, metric").fetchall()
            db_con.close()
            by_day: dict[str, dict[str, float]] = {}
            for d, m, v in rows:
                by_day.setdefault(d, {})[m] = v
            self.assertEqual(by_day["2026-11-30"], {"pageviews": 99.0})
            self.assertEqual(by_day["2026-12-01"], {"pageviews": 0.0, "visitors": 0.0, "visits": 0.0})
            self.assertEqual(by_day["2026-12-02"], {"pageviews": 1.0, "visitors": 1.0, "visits": 1.0})

    def test_hybrid_source_falls_back_for_unmigrated_domain(self):
        conn = sqlite3.connect(":memory:")
        make_schema(conn, ("202612",))
        conn.execute("INSERT INTO sites VALUES ('s1','Migrated','[\"migrated.com\"]','active',1)")
        conn.commit()
        pvuv_src = pvuv.PvuvSource(InMemoryPvuvClient(conn))

        class FakeUmami:
            def website(self, domain):
                return "umami-legacy-id" if domain == "legacy.com" else None
            def days(self, wid, first, last):
                return {"2026-12-02": {"pageviews": 7, "visitors": 3}}
            def day(self, wid, s, e):
                return {"visits": 4}

        hybrid = ops_mod.HybridAnalyticsSource(pvuv_src, lambda: FakeUmami())
        self.assertEqual(hybrid.website("migrated.com"), "s1")
        self.assertTrue(hybrid.is_complete_snapshot("s1"))
        self.assertEqual(hybrid.website("legacy.com"), "umami-legacy-id")
        self.assertFalse(hybrid.is_complete_snapshot("umami-legacy-id"))
        self.assertEqual(hybrid.days("umami-legacy-id", date(2026, 12, 2), date(2026, 12, 2)), {"2026-12-02": {"pageviews": 7, "visitors": 3}})


if __name__ == "__main__":
    unittest.main()
