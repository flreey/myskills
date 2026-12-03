#!/usr/bin/env python3
"""Unit tests for PVUV hybrid VPS client, report.py PVUV mode, and ops.py snapshot handling."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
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

        umami_calls = []
        def load_fake_umami():
            umami_calls.append(1)
            return FakeUmami()

        hybrid = ops_mod.HybridAnalyticsSource(pvuv_src, load_fake_umami)
        # PVUV-only signal lookup for an unmigrated/archived domain must NOT wake legacy Umami
        self.assertIsNone(hybrid.site_signals_for_domain("legacy.com"))
        self.assertEqual(umami_calls, [])
        self.assertEqual(hybrid.website("migrated.com"), "s1")
        self.assertTrue(hybrid.is_complete_snapshot("s1"))
        self.assertEqual(hybrid.website("legacy.com"), "umami-legacy-id")
        self.assertEqual(umami_calls, [1])
        self.assertFalse(hybrid.is_complete_snapshot("umami-legacy-id"))
        self.assertEqual(hybrid.days("umami-legacy-id", date(2026, 12, 2), date(2026, 12, 2)), {"2026-12-02": {"pageviews": 7, "visitors": 3}})
        self.assertIsNone(hybrid.site_signals("umami-legacy-id"))

    def test_pvuv_signals_render_and_graceful_degradation(self):
        conn = sqlite3.connect(":memory:")
        make_schema(conn, ("202612",))
        conn.execute("INSERT INTO sites VALUES ('s1','Demo','[\"demo.com\"]','active',1)")
        ts = int(datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
        conn.execute("INSERT INTO events_202612 VALUES ('s1', ?, 'v1', 'sess1', 'pageview', '/', 'chatgpt.com', 'US', 'clean')", (ts,))
        conn.execute("INSERT INTO sessions VALUES ('s1', 'sess1', 'v1', ?, ?, 30000, 0, 'referral', 'clean')", (ts, ts))
        conn.commit()

        class SignalPvuvClient(InMemoryPvuvClient):
            def __init__(self, c, responses):
                super().__init__(c)
                self.api_token = "pvuv_test_tok"
                self._responses = responses

            def api_get(self, path, params=None, timeout=15):
                return self._responses.get(path)

        # Case 1: rolling 24h ending now -> full signals with edge coverage dates
        now_dt = datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc)
        now_ms = int(now_dt.timestamp() * 1000)
        start_ms = now_ms - 86_400_000
        end_ms = now_ms
        client = SignalPvuvClient(conn, {
            "/v1/sites/s1/quality": {"totals": {"clean": 90, "suspect": 2, "bot": 3, "crawler": 5}},
            "/v1/sites/s1/alerts": {"alerts": [{"id": "bot_burst", "severity": "critical", "title": "Invalid spike", "detail": "bot share 45%"}]},
            "/v1/sites/s1/breakdown": {"rows": [{"key": "ai_search", "pv": 12, "uv": 4}]},
            "/v1/sites/s1/edge": {
                "available": True, "zone": "demo.com",
                "totals": {"requests": 500, "html_requests": 200, "pv": 90, "gap": 110, "gap_share": 0.55},
                "days": [{"day": "2026-12-01"}, {"day": "2026-12-02"}],
                "agents": [{"user_agent": "OAI-SearchBot/1.0", "requests": 60}],
            },
        })
        rep = report_mod.build_pvuv_report(client, {"id": "s1", "name": "Demo", "domain": "demo.com"}, start_ms, end_ms, now_ms=now_ms)
        self.assertIn("pvuv_signals", rep)
        self.assertEqual(rep["pvuv_signals"]["quality"]["invalid_share"], 0.1)
        self.assertEqual(rep["pvuv_signals"]["edge"]["first_day"], "2026-12-01")
        self.assertEqual(rep["pvuv_signals"]["edge"]["last_day"], "2026-12-02")
        rendered = report_mod.render(rep)
        self.assertIn("Traffic quality (PVUV 24h): clean 90 | suspect 2 | bot 3 | crawler 5", rendered)
        self.assertIn("[critical] Invalid spike", rendered)
        self.assertIn("ai_search", rendered)
        self.assertIn("Cloudflare edge (PVUV 24h [2026-12-01..2026-12-02]):", rendered)
        self.assertIn("OAI-SearchBot/1.0(60)", rendered)

        # Case 2: historical date (even yesterday at 04:00 UTC) or unsupported span (e.g. 2 days) must NOT attach live rolling signals
        hist_s, hist_e = report_mod.date_range(None, "2020-04-01", "2020-04-01", zone=report_mod.zone_for("UTC"))
        rep_hist = report_mod.build_pvuv_report(client, {"id": "s1", "name": "Demo", "domain": "demo.com"}, hist_s, hist_e, now_ms=now_ms)
        self.assertNotIn("pvuv_signals", rep_hist)
        yest_s, yest_e = report_mod.date_range(None, "2026-12-02", "2026-12-02", zone=report_mod.zone_for("UTC"))
        early_next_ms = int(datetime(2026, 12, 3, 4, 0, tzinfo=timezone.utc).timestamp() * 1000)
        rep_yest = report_mod.build_pvuv_report(client, {"id": "s1", "name": "Demo", "domain": "demo.com"}, yest_s, yest_e, now_ms=early_next_ms)
        self.assertNotIn("pvuv_signals", rep_yest)
        rep_2d = report_mod.build_pvuv_report(client, {"id": "s1", "name": "Demo", "domain": "demo.com"}, now_ms - 2 * 86_400_000, now_ms, now_ms=now_ms)
        self.assertNotIn("pvuv_signals", rep_2d)

        # Case 3: malformed edge.agents (dict or inf/1e309) & non-numeric count must NOT break SQL report or drop critical alert
        client_bad_edge = SignalPvuvClient(conn, {
            "/v1/sites/s1/quality": {"totals": {"clean": 100, "suspect": "bad", "bot": float("inf"), "crawler": 5}},
            "/v1/sites/s1/alerts": {"alerts": [{"id": "bot_burst", "severity": "critical", "title": "Real critical", "detail": "bot 50%"}]},
            "/v1/sites/s1/edge": {
                "available": True, "zone": "demo.com",
                "totals": {"html_requests": "oops", "gap_share": float("nan")},
                "agents": [{"user_agent": "Bot/1", "requests": float("inf")}],
                "days": "bad",
            },
        })
        rep_bad = report_mod.build_pvuv_report(client_bad_edge, {"id": "s1", "name": "Demo", "domain": "demo.com"}, start_ms, end_ms, now_ms=now_ms)
        self.assertEqual(rep_bad["backend"], "pvuv")
        self.assertEqual(rep_bad["pvuv_signals"]["alerts"][0]["title"], "Real critical")
        self.assertEqual(rep_bad["pvuv_signals"]["edge"]["top_agents"], [{"user_agent": "Bot/1", "requests": 0}])
        self.assertEqual(rep_bad["pvuv_signals"]["edge"]["gap_share"], 0.0)

        # Case 4: edge available=False degrades cleanly without error
        client_pending = SignalPvuvClient(conn, {
            "/v1/sites/s1/edge": {"available": False, "zone": None, "totals": {}, "agents": []},
        })
        rep2 = report_mod.build_pvuv_report(client_pending, {"id": "s1", "name": "Demo", "domain": "demo.com"}, start_ms, end_ms, now_ms=now_ms)
        self.assertIn("pending first daily pull", report_mod.render(rep2))

    def test_redirect_refused_without_forwarding_credentials(self):
        hits = []

        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def _handle(self):
                hits.append((self.command, self.path, self.headers.get("Authorization")))
                if self.path.startswith("/v1/"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/leaked")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"ok":true,"rows":[]}')

            do_GET = _handle
            do_POST = _handle

        srv = HTTPServer(("127.0.0.1", 0), RedirectHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            client = pvuv.PvuvClient(
                api_host=f"http://127.0.0.1:{srv.server_port}",
                sql_token="secret-sql-tok",
                api_token="secret-api-tok",
            )
            with self.assertRaises(RuntimeError) as ctx:
                client.sql("SELECT 1")
            self.assertIn("302", str(ctx.exception))
            self.assertIsNone(client.api_get("/v1/sites/s1/alerts"))
            # Neither call may follow the redirect to /leaked
            self.assertEqual([p for _, p, _ in hits], ["/v1/sql", "/v1/sites/s1/alerts"])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_ops_guard_and_weekly_pvuv_signals(self):
        conn = sqlite3.connect(":memory:")
        make_schema(conn, ("202612",))
        conn.execute("INSERT INTO sites VALUES ('s1','Demo','[\"demo.com\"]','active',1)")
        ts = int(datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).timestamp() * 1000)
        conn.execute("INSERT INTO events_202612 VALUES ('s1', ?, 'v1', 'sess1', 'pageview', '/', '', 'US', 'clean')", (ts,))
        conn.commit()

        edge_calls = []

        class GuardPvuvClient(InMemoryPvuvClient):
            def __init__(self, c, alert_list):
                super().__init__(c)
                self.api_token = "pvuv_test_tok"
                self._alert_list = alert_list

            def api_get(self, path, params=None, timeout=15):
                if path.endswith("/alerts"):
                    return {"alerts": self._alert_list}
                if path.endswith("/quality"):
                    return {"totals": {"clean": 100, "suspect": 1, "bot": 2, "crawler": 5}}
                if path.endswith("/edge"):
                    edge_calls.append(path)
                    return {
                        "available": True, "zone": "demo.com",
                        "totals": {"html_requests": 150, "pv": 100, "gap": 50},
                        "days": [{"day": "2026-12-02"}],
                        "agents": [{"user_agent": "ClaudeBot/1.0", "requests": 20}],
                    }
                return None

        # Warning-only alerts should NOT spam guard, while critical alerts MUST trigger guard (without calling /edge)
        src = pvuv.PvuvSource(GuardPvuvClient(conn, [
            {"id": "source_concentration", "severity": "warning", "title": "One source dominates", "detail": "chatgpt 68%"},
            {"id": "invalid_share", "severity": "critical", "title": "Invalid traffic spike", "detail": "42% bots"},
        ]))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            portfolio = {
                "thresholds": {
                    "validate_weeks": 8, "maintain_impressions_7d": 500, "maintain_north_star_7d": 10,
                    "growth_visitors_7d": 100, "monetize_visitors_7d": 300, "small_sample": 30,
                    "use_rate": 0.2, "done_rate": 0.6, "error_rate": 0.1, "takeaway_rate": 0.3,
                },
                "sites": [{"domain": "demo.com", "project": td, "types": ["tool"], "stage": "validate", "since": "2026-12-01", "sells": False}],
            }
            sources = ops_mod.Sources(root, factories={"umami": lambda: src, "pvuv": lambda: src, "gsc": None, "bing": None, "cloudflare": None})
            alerts = ops_mod.guard(root, portfolio, sources, today=date(2026, 12, 3))
            pvuv_alerts = [a for a in alerts if "PVUV 告警" in a]
            self.assertEqual(len(pvuv_alerts), 1)
            self.assertIn("Invalid traffic spike", pvuv_alerts[0])
            self.assertEqual(edge_calls, [])

            today_utc = datetime.now(timezone.utc).date()
            rep = ops_mod.weekly(root, portfolio, end=today_utc - timedelta(days=1), checks=[], sources=sources)
            md = ops_mod.render_weekly(rep)
            self.assertIn("PVUV 质量/边缘（近 7 天滚动", md)
            self.assertIn("[2026-12-02]", md)
            self.assertIn("ClaudeBot/1.0(20)", md)
            # Explicit non-default dates (2 days ago, today, or old month) must NOT attach live rolling signals
            for non_default in (today_utc - timedelta(days=2), today_utc, date(2026, 10, 1)):
                r_skip = ops_mod.weekly(root, portfolio, end=non_default, checks=[], sources=sources)
                self.assertNotIn("pvuv_signals", r_skip["sites"][0])

    def test_weekly_never_wakes_legacy_umami_when_pvuv_missing_or_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            portfolio = {
                "thresholds": {
                    "validate_weeks": 8, "maintain_impressions_7d": 500, "maintain_north_star_7d": 10,
                    "growth_visitors_7d": 100, "monetize_visitors_7d": 300, "small_sample": 30,
                    "use_rate": 0.2, "done_rate": 0.6, "error_rate": 0.1, "takeaway_rate": 0.3,
                },
                "sites": [{"domain": "demo.com", "project": td, "types": ["tool"], "stage": "validate", "since": "2026-12-01", "sells": False}],
            }
            missing_env = str(root / "no-such-env")
            for backend in ("auto", "umami"):
                with mock.patch.dict(os.environ, {"SITE_MEASURE_BACKEND": backend, "PVUV_HYBRID_ENV": missing_env}, clear=True):
                    with mock.patch.object(ops_mod, "_load_legacy_umami", side_effect=AssertionError("legacy Umami must not be loaded")) as legacy:
                        rep = ops_mod.weekly(root, portfolio, checks=[], sources=ops_mod.Sources(root))
                        self.assertNotIn("pvuv_signals", rep["sites"][0])
                        self.assertEqual(legacy.call_count, 0)


if __name__ == "__main__":
    unittest.main()
