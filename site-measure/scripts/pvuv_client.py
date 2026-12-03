#!/usr/bin/env python3
"""Read-only PVUV hybrid VPS client for site-measure (ops.py & report.py).

Reads PVUV_API_URL / PVUV_API_HOST (or API_HOST) and PVUV_SQL_TOKEN (or SQL_API_TOKEN)
from environment variables or PVUV_HYBRID_ENV (default ~/Projects/pvuv/.hybrid-env.local).
Never creates or mutates data.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_ENV = Path(os.environ.get("PVUV_HYBRID_ENV") or (Path.home() / "Projects" / "pvuv" / ".hybrid-env.local")).expanduser()
RESERVED_EVENTS = ("pageview", "page_leave", "page_pulse", "outbound_click", "identify", "form_start", "form_submit")
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so Bearer credentials are never forwarded cross-origin or over plaintext HTTP."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code, f"Redirect refused ({code})", headers, fp)


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _safe_int(value, default: int = 0) -> int:
    try:
        if isinstance(value, bool) or value is None:
            return default
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value, default: float = 0.0) -> float:
    try:
        if isinstance(value, bool) or value is None:
            return default
        f = float(value)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError, OverflowError):
        return default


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


def resolve_api_token(api_token: str | None = None, env_path: Path = DEFAULT_ENV) -> str:
    """Resolve optional read-only PVUV REST API token (PVUV_TOKEN or API_TOKEN)."""
    if api_token and api_token.strip():
        return api_token.strip()
    env = load_env(env_path)
    return (os.environ.get("PVUV_TOKEN") or env.get("PVUV_TOKEN") or env.get("API_TOKEN") or "").strip()


def rolling_pvuv_period(start_ms: int, end_ms: int, now_ms: int | None = None) -> str | None:
    """Map a rolling window ending near 'now' to an exact PVUV REST period, or None for historical/unsupported spans."""
    if now_ms is None:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    # Historical or calendar-dated ranges must not be annotated with live rolling PVUV signals.
    if abs(now_ms - end_ms) > 5 * 60 * 1000:
        return None
    days = (end_ms - start_ms) / 86_400_000.0
    if 0.85 <= days <= 1.15:
        return "24h"
    if 6.85 <= days <= 7.15:
        return "7d"
    if 29.85 <= days <= 30.15:
        return "30d"
    if 89.85 <= days <= 90.15:
        return "90d"
    return None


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
    def __init__(
        self,
        api_host: str | None = None,
        sql_token: str | None = None,
        env_path: Path = DEFAULT_ENV,
        api_token: str | None = None,
    ):
        resolved_host, resolved_tok = resolve_endpoint(api_host, env_path)
        self.api_host = resolved_host
        self.sql_token = (sql_token or resolved_tok).strip()
        self.api_token = resolve_api_token(api_token, env_path)
        if not self.api_host or not self.sql_token:
            raise ValueError(f"PVUV hybrid credentials missing (set PVUV_API_URL/PVUV_SQL_TOKEN or {env_path})")
        self._base = normalize_api_base(self.api_host)
        self._sites_cache: dict[str, dict] | None = None
        self._tables_cache: set[str] | None = None

    def api_get(self, path: str, params: dict | None = None, timeout: int = 15) -> dict | None:
        """Read-only GET against PVUV /v1 REST endpoints. Returns None when unconfigured or unreachable."""
        token = getattr(self, "api_token", "") or ""
        if not token:
            return None
        query = urllib.parse.urlencode({k: v for k, v in (params or {}).items() if v is not None and v != ""})
        url = f"{self._base}{path}" + (f"?{query}" if query else "")
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
                "User-Agent": "site-measure-pvuv/1",
            },
        )
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001 - optional enrichment must never break core SQL reports
            return None
        return data if isinstance(data, dict) else None

    def alerts(self, site_id: str, period: str = "7d") -> dict | None:
        return self.api_get(f"/v1/sites/{urllib.parse.quote(site_id, safe='')}/alerts", {"period": period})

    def quality(self, site_id: str, period: str = "7d") -> dict | None:
        return self.api_get(f"/v1/sites/{urllib.parse.quote(site_id, safe='')}/quality", {"period": period})

    def edge(self, site_id: str, period: str = "7d") -> dict | None:
        return self.api_get(f"/v1/sites/{urllib.parse.quote(site_id, safe='')}/edge", {"period": period})

    def bot_categories(self, site_id: str, period: str = "7d", limit: int = 10) -> list[dict]:
        data = self.api_get(
            f"/v1/sites/{urllib.parse.quote(site_id, safe='')}/breakdown",
            {"period": period, "dim": "bot_category", "limit": limit},
        )
        rows = data.get("rows") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return []
        out: list[dict] = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            pv = _safe_int(r.get("pv"))
            if pv > 0:
                out.append({"category": str(r.get("key") or "uncategorized"), "pv": pv, "uv": _safe_int(r.get("uv"))})
        return out

    def site_signals(
        self,
        site_id: str,
        period: str = "7d",
        include_quality: bool = True,
        include_bot_categories: bool = True,
        include_edge: bool = True,
        limit: int = 8,
    ) -> dict | None:
        """Compact read-only summary of PVUV quality, alerts, bot categories, and CF edge requests.

        Each endpoint is parsed independently so one malformed payload never drops alerts or breaks reports.
        """
        al = self.alerts(site_id, period)
        ed = self.edge(site_id, period) if include_edge else None
        ql = self.quality(site_id, period) if include_quality else None
        cats = self.bot_categories(site_id, period, limit=limit) if include_bot_categories else []

        out: dict = {"period": period}
        has_any = False

        if isinstance(ql, dict) and isinstance(ql.get("totals"), dict):
            t = ql["totals"]
            clean = _safe_int(t.get("clean"))
            suspect = _safe_int(t.get("suspect"))
            bot = _safe_int(t.get("bot"))
            crawler = _safe_int(t.get("crawler"))
            total_pv = clean + suspect + bot + crawler
            out["quality"] = {
                "clean": clean,
                "suspect": suspect,
                "bot": bot,
                "crawler": crawler,
                "invalid_share": round((suspect + bot + crawler) / total_pv, 4) if total_pv else 0.0,
            }
            has_any = True

        if isinstance(al, dict) and isinstance(al.get("alerts"), list):
            out["alerts"] = [
                {
                    "id": str(a.get("id") or ""),
                    "severity": str(a.get("severity") or "warning").lower(),
                    "title": str(a.get("title") or ""),
                    "detail": str(a.get("detail") or ""),
                }
                for a in al["alerts"]
                if isinstance(a, dict)
            ]
            has_any = True

        if cats:
            out["bot_categories"] = cats
            has_any = True

        if isinstance(ed, dict):
            totals = ed.get("totals") if isinstance(ed.get("totals"), dict) else {}
            raw_agents = ed.get("agents") if isinstance(ed.get("agents"), list) else []
            agents = [
                {"user_agent": str(a.get("user_agent") or ""), "requests": _safe_int(a.get("requests"))}
                for a in raw_agents[:5]
                if isinstance(a, dict) and a.get("user_agent")
            ]
            raw_days = ed.get("days") if isinstance(ed.get("days"), list) else []
            covered_days = sorted(
                str(d.get("day"))
                for d in raw_days
                if isinstance(d, dict) and isinstance(d.get("day"), str) and d.get("day")
            )
            out["edge"] = {
                "available": bool(ed.get("available")),
                "zone": ed.get("zone") if isinstance(ed.get("zone"), str) else None,
                "requests": _safe_int(totals.get("requests")),
                "html_requests": _safe_int(totals.get("html_requests")),
                "pv": _safe_int(totals.get("pv")),
                "gap": _safe_int(totals.get("gap")),
                "gap_share": _safe_float(totals.get("gap_share")),
                "days_count": len(covered_days),
                "first_day": covered_days[0] if covered_days else None,
                "last_day": covered_days[-1] if covered_days else None,
                "top_agents": agents,
            }
            has_any = True

        return out if has_any else None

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
            with _NO_REDIRECT_OPENER.open(req, timeout=30) as resp:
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

    def site_signals(
        self,
        site_id: str,
        period: str = "7d",
        include_quality: bool = False,
        include_bot_categories: bool = False,
        include_edge: bool = True,
    ) -> dict | None:
        return self.client.site_signals(
            site_id,
            period=period,
            include_quality=include_quality,
            include_bot_categories=include_bot_categories,
            include_edge=include_edge,
        )

    def site_signals_for_domain(
        self,
        domain: str,
        period: str = "7d",
        include_quality: bool = False,
        include_bot_categories: bool = False,
        include_edge: bool = True,
    ) -> dict | None:
        sid = self.website(domain)
        return (
            self.site_signals(
                sid,
                period=period,
                include_quality=include_quality,
                include_bot_categories=include_bot_categories,
                include_edge=include_edge,
            )
            if sid
            else None
        )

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
