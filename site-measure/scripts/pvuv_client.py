#!/usr/bin/env python3
"""Read-only PVUV hybrid VPS client for site-measure (ops.py & report.py).

Reads PVUV_API_URL / PVUV_API_HOST (or API_HOST) and PVUV_SQL_TOKEN (or SQL_API_TOKEN)
from environment variables or PVUV_HYBRID_ENV (default ~/Projects/pvuv/.hybrid-env.local).
Never creates or mutates data.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ENV = Path(os.environ.get("PVUV_HYBRID_ENV") or (Path.home() / "Projects" / "pvuv" / ".hybrid-env.local")).expanduser()
RESERVED_EVENTS = ("pageview", "page_leave", "page_pulse", "outbound_click", "identify", "form_start", "form_submit")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def load_env(path: Path = DEFAULT_ENV) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def resolve_endpoint(api_host: str | None = None, env_path: Path = DEFAULT_ENV) -> tuple[str, str]:
    """Resolve (raw_endpoint, sql_token) from explicit args, env vars, or env file."""
    env = load_env(env_path)
    raw = (
        api_host
        or os.environ.get("PVUV_API_URL")
        or os.environ.get("PVUV_API_HOST")
        or env.get("PVUV_API_URL")
        or env.get("API_HOST")
        or ""
    ).strip()
    tok = (os.environ.get("PVUV_SQL_TOKEN") or env.get("SQL_API_TOKEN") or "").strip()
    return raw, tok


def normalize_api_base(raw: str) -> str:
    raw = raw.strip().rstrip("/")
    if not raw:
        raise ValueError("PVUV API endpoint is empty")
    url = raw if "://" in raw else f"https://{raw}"
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in _LOCAL_HOSTS:
        raise ValueError(f"Refusing to send PVUV SQL credentials over plaintext http:// ({host})")
    if parsed.scheme not in ("https", "http") or not host:
        raise ValueError(f"Invalid PVUV API endpoint: {raw}")
    return url


def pvuv_configured(env_path: Path = DEFAULT_ENV) -> bool:
    raw, tok = resolve_endpoint(None, env_path)
    return bool(raw and tok)


def normalize_domain(domain: str) -> str:
    return domain.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0].removeprefix("www.")


def month_suffixes(start_ms: int, end_ms: int) -> list[str]:
    start_dt = datetime.fromtimestamp(start_ms / 1000, timezone.utc)
    end_dt = datetime.fromtimestamp(max(start_ms, end_ms) / 1000, timezone.utc)
    y, m = start_dt.year, start_dt.month
    out: list[str] = []
    while (y, m) <= (end_dt.year, end_dt.month):
        out.append(f"{y:04d}{m:02d}")
        m += 1
        if m > 12:
            m = 1
            y += 1
    return out


class PvuvClient:
    def __init__(self, api_host: str | None = None, sql_token: str | None = None, env_path: Path = DEFAULT_ENV):
        resolved_host, resolved_tok = resolve_endpoint(api_host, env_path)
        self.api_host = resolved_host
        self.sql_token = (sql_token or resolved_tok).strip()
        if not self.api_host or not self.sql_token:
            raise ValueError(f"PVUV hybrid credentials missing (set PVUV_API_URL/PVUV_SQL_TOKEN or {env_path})")
        self._base = normalize_api_base(self.api_host)
        self._sites_cache: dict[str, dict] | None = None
        self._tables_cache: set[str] | None = None

    def sql(self, query: str, params: list | None = None, limit: int = 5000) -> list[dict]:
        body = json.dumps({"sql": query, "params": params or [], "limit": limit}).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base}/v1/sql",
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self.sql_token}",
                "Content-Type": "application/json",
                "User-Agent": "site-measure-pvuv/1",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                parsed = json.loads(e.read().decode("utf-8", "replace"))
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                    detail = ": " + parsed["error"][:120]
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError(f"PVUV SQL HTTP {e.code}{detail}") from None
        except urllib.error.URLError as e:
            raise RuntimeError(f"PVUV SQL unreachable: {e.reason}") from None
        if not isinstance(data, dict) or not data.get("ok"):
            err = data.get("error") if isinstance(data, dict) else None
            msg = str(err)[:120] if err else "query failed"
            raise RuntimeError(f"PVUV SQL error: {msg}")
        return data.get("rows") or []

    def event_tables(self, start_ms: int, end_ms: int) -> list[str]:
        if self._tables_cache is None:
            rows = self.sql("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'events_[0-9][0-9][0-9][0-9][0-9][0-9]'")
            self._tables_cache = {str(r["name"]) for r in rows}
        wanted = [f"events_{s}" for s in month_suffixes(start_ms, end_ms)]
        return [t for t in wanted if t in self._tables_cache]

    def sites(self) -> dict[str, dict]:
        if self._sites_cache is None:
            rows = self.sql("SELECT site_id, name, allowed_domains FROM sites WHERE status = 'active' ORDER BY created_at")
            mapping: dict[str, dict] = {}
            for r in rows:
                try:
                    domains = json.loads(r["allowed_domains"] or "[]")
                except ValueError:
                    domains = []
                for d in domains:
                    nd = normalize_domain(str(d))
                    if nd and nd not in mapping:
                        mapping[nd] = {"id": r["site_id"], "name": r["name"], "domain": nd}
            self._sites_cache = mapping
        return self._sites_cache

    def find_site(self, domain: str) -> dict | None:
        return self.sites().get(normalize_domain(domain))


class PvuvSource:
    """Drop-in replacement for UmamiSource in ops.py backed by PVUV hybrid SQLite."""

    complete_snapshots = True

    def __init__(self, client: PvuvClient | None = None):
        self.client = client or PvuvClient()

    def website(self, domain: str) -> str | None:
        site = self.client.find_site(domain)
        return site["id"] if site else None

    def day(self, site_id: str, start_ms: int, end_ms: int) -> dict[str, float]:
        tables = self.client.event_tables(start_ms, end_ms)
        if not tables:
            return {"pageviews": 0, "visitors": 0, "visits": 0}
        unions = " UNION ALL ".join(
            f"SELECT event, visitor_id, session_id FROM {t} WHERE site_id = ? AND ts >= ? AND ts <= ? AND verdict NOT IN ('bot','crawler')"
            for t in tables
        )
        binds: list = []
        for _ in tables:
            binds.extend([site_id, start_ms, end_ms])
        totals = self.client.sql(
            f"""SELECT
                  SUM(CASE WHEN event = 'pageview' THEN 1 ELSE 0 END) AS pageviews,
                  COUNT(DISTINCT CASE WHEN event = 'pageview' THEN visitor_id END) AS visitors,
                  COUNT(DISTINCT CASE WHEN event = 'pageview' THEN session_id END) AS visits
                FROM ({unions})""",
            binds,
        )
        t0 = totals[0] if totals else {}
        out: dict[str, float] = {
            "pageviews": int(t0.get("pageviews") or 0),
            "visitors": int(t0.get("visitors") or 0),
            "visits": int(t0.get("visits") or 0),
        }
        reserved_sql = ",".join(f"'{e}'" for e in RESERVED_EVENTS)
        ev_rows = self.client.sql(
            f"SELECT event, COUNT(*) AS cnt FROM ({unions}) WHERE event NOT IN ({reserved_sql}) GROUP BY event LIMIT 500",
            binds,
        )
        for r in ev_rows:
            out["event:" + str(r["event"])] = int(r["cnt"] or 0)
        return out

    def days(self, site_id: str, first: date, last: date) -> dict[str, dict[str, float]]:
        start_ms = int(datetime(first.year, first.month, first.day, tzinfo=timezone.utc).timestamp() * 1000)
        end_ms = int((datetime(last.year, last.month, last.day, tzinfo=timezone.utc) + timedelta(days=1)).timestamp() * 1000) - 1
        out: dict[str, dict[str, float]] = {}

        tables = self.client.event_tables(start_ms, end_ms)
        if not tables:
            return out
        covered_months = {t.removeprefix("events_") for t in tables}
        # Pre-seed every day whose monthly partition exists so zero-event days
        # cleanly overwrite stale snapshots while missing partitions remain unknown.
        cur = first
        while cur <= last:
            if f"{cur.year:04d}{cur.month:02d}" in covered_months:
                out[cur.isoformat()] = {"pageviews": 0, "visitors": 0, "visits": 0}
            cur += timedelta(days=1)

        unions = " UNION ALL ".join(
            f"SELECT event, visitor_id, session_id, ts FROM {t} WHERE site_id = ? AND ts >= ? AND ts <= ? AND verdict NOT IN ('bot','crawler')"
            for t in tables
        )
        binds: list = []
        for _ in tables:
            binds.extend([site_id, start_ms, end_ms])

        pv_rows = self.client.sql(
            f"""SELECT
                  strftime('%Y-%m-%d', ts / 1000, 'unixepoch') AS day,
                  SUM(CASE WHEN event = 'pageview' THEN 1 ELSE 0 END) AS pageviews,
                  COUNT(DISTINCT CASE WHEN event = 'pageview' THEN visitor_id END) AS visitors,
                  COUNT(DISTINCT CASE WHEN event = 'pageview' THEN session_id END) AS visits
                FROM ({unions})
                GROUP BY day
                ORDER BY day""",
            binds,
        )
        for r in pv_rows:
            d = str(r["day"])
            out[d] = {
                "pageviews": int(r["pageviews"] or 0),
                "visitors": int(r["visitors"] or 0),
                "visits": int(r["visits"] or 0),
            }

        reserved_sql = ",".join(f"'{e}'" for e in RESERVED_EVENTS)
        ev_rows = self.client.sql(
            f"""SELECT
                  strftime('%Y-%m-%d', ts / 1000, 'unixepoch') AS day,
                  event,
                  COUNT(*) AS cnt
                FROM ({unions})
                WHERE event NOT IN ({reserved_sql})
                GROUP BY day, event""",
            binds,
            limit=5000,
        )
        for r in ev_rows:
            d = str(r["day"])
            out.setdefault(d, {"pageviews": 0, "visitors": 0, "visits": 0})["event:" + str(r["event"])] = int(r["cnt"] or 0)

        return out
