#!/usr/bin/env python3
"""Read-only Umami traffic report for one website (replaces per-project GA4 report scripts).

    python3 report.py --domain example.com [--days 7 | --start 2026-10-01 --end 2026-10-07]
                      [--timezone America/Los_Angeles] [--limit 10] [--daily] [--format text|json]

Authenticates exactly like the Umami tool (`UMAMI_API_KEY`, else credentials.local.txt in the tool
root, default ~/Projects/umami, override with UMAMI_TOOL_ROOT). It looks websites up by domain and
never creates or changes anything. --start/--end are calendar days in --timezone (default UTC; use the
GA property's time zone when comparing with GA) and --end is inclusive.
"""
import argparse
from datetime import date, datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import sys
import urllib.parse
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SCHEMA = "site-analytics/report@1"
TOOL_ROOT = Path(os.environ.get("UMAMI_TOOL_ROOT", Path.home() / "Projects" / "umami")).expanduser()
DIMENSIONS = [("pages", "path"), ("referrers", "referrer"), ("channels", "channel"), ("events", "event"),
              ("countries", "country")]
DAY_MS = 86_400_000


def load_tool():
    path = TOOL_ROOT / "scripts" / "add-website.py"
    if not path.is_file():
        raise ValueError("Umami tool not found at " + str(path) + "; set UMAMI_TOOL_ROOT")
    spec = importlib.util.spec_from_file_location("umami_registration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def number(value):
    """Umami 3 returns plain numbers; Umami 2 returned {value, prev}."""
    if isinstance(value, dict):
        value = value.get("value", 0)
    return value if isinstance(value, (int, float)) else 0


def totals(raw):
    pageviews, visitors, visits = number(raw.get("pageviews")), number(raw.get("visitors")), number(raw.get("visits"))
    bounces, seconds = number(raw.get("bounces")), number(raw.get("totaltime"))
    return {
        "pageviews": pageviews, "visitors": visitors, "visits": visits, "bounces": bounces,
        "bounce_rate": round(bounces / visits, 3) if visits else None,
        "avg_visit_seconds": round(seconds / visits) if visits else None,
        "views_per_visit": round(pageviews / visits, 2) if visits else None,
    }


def previous(raw):
    if isinstance(raw.get("comparison"), dict):
        return totals(raw["comparison"])
    if isinstance(raw.get("pageviews"), dict):  # Umami 2 shape
        return totals({key: {"value": value.get("prev", 0)} for key, value in raw.items() if isinstance(value, dict)})
    return None


def rows(raw):
    items = raw.get("data", []) if isinstance(raw, dict) else raw
    result = []
    for item in items or []:
        name = item.get("x", item.get("name"))
        count = item.get("y", item.get("value"))
        result.append({"value": "(none)" if name in (None, "") else str(name), "count": number(count)})
    return result


def build_report(client, website, start_ms, end_ms, limit=10, daily=False, tz_name="UTC"):
    """client.request(path) returns parsed JSON; website has id, name and domain."""
    zone = ZoneInfo(tz_name)
    base = "/api/websites/" + website["id"]
    span = urllib.parse.urlencode({"startAt": start_ms, "endAt": end_ms})
    stats = client.request(base + "/stats?" + span)
    report = {
        "schema": SCHEMA,
        "website": {"id": website["id"], "name": website.get("name"), "domain": website.get("domain")},
        "range": {"start": iso(start_ms, zone), "end": iso(end_ms, zone), "days": round((end_ms - start_ms) / DAY_MS, 2),
                  "timezone": tz_name},
        "totals": totals(stats),
        "previous_period": previous(stats),
        "top": {},
    }
    for key, kind in DIMENSIONS:
        query = urllib.parse.urlencode({"startAt": start_ms, "endAt": end_ms, "type": kind, "limit": limit})
        report["top"][key] = rows(client.request(base + "/metrics?" + query))[:limit]
    if daily:
        query = urllib.parse.urlencode({"startAt": start_ms, "endAt": end_ms, "unit": "day", "timezone": tz_name})
        series = client.request(base + "/pageviews?" + query)
        visits = {row["x"]: number(row["y"]) for row in series.get("sessions", [])}
        report["daily"] = [{"date": row["x"][:10], "pageviews": number(row["y"]), "visits": visits.get(row["x"], 0)}
                           for row in series.get("pageviews", [])]
    return report


def iso(ms, zone=timezone.utc):
    return datetime.fromtimestamp(ms / 1000, zone).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def zone_for(name):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Unknown --timezone " + repr(name) + "; use an IANA name such as America/Los_Angeles")


def date_range(days=None, start=None, end=None, now=None, zone=timezone.utc):
    now = now or datetime.now(timezone.utc)
    if start or end:
        if not (start and end):
            raise ValueError("Pass both --start and --end (YYYY-MM-DD)")
        first, last = date.fromisoformat(start), date.fromisoformat(end)
        if last < first:
            raise ValueError("--end is before --start")
        # Midnight to midnight in the zone, so a day with a DST change lasts 23 or 25 hours.
        begin = datetime(first.year, first.month, first.day, tzinfo=zone)
        finish = datetime(last.year, last.month, last.day, tzinfo=zone) + timedelta(days=1)
        return int(begin.timestamp() * 1000), int(finish.timestamp() * 1000) - 1
    days = 7 if days is None else days
    if days <= 0:
        raise ValueError("--days must be positive")
    end_ms = int(now.timestamp() * 1000)
    return end_ms - days * DAY_MS, end_ms


def find_website(api, tool, domain=None, website_id=None):
    if website_id:
        website = api.request("/api/websites/" + str(uuid.UUID(website_id)))
        return {"id": website["id"], "name": website.get("name"), "domain": website.get("domain")}
    website = api.find(tool.normalize_domain(domain))  # lookup only; never ensure/create
    if not website:
        raise ValueError("No Umami website for " + domain + "; connect the site first (umami-connect)")
    return {"id": website["id"], "name": website.get("name"), "domain": website.get("domain")}


def fmt(value, suffix=""):
    return "-" if value is None else str(value) + suffix


def change(now, before):
    if before in (None, 0) or now is None:
        return ""
    return " ({:+.0%})".format((now - before) / before)


def render(report):
    t, p = report["totals"], report["previous_period"] or {}
    label = "PVUV report: " if report.get("backend") == "pvuv" else "Umami report: "
    lines = [
        label + (report["website"]["name"] or "") + " (" + (report["website"]["domain"] or report["website"]["id"]) + ")",
        "range: " + report["range"]["start"] + " to " + report["range"]["end"] + " (" + report["range"]["timezone"]
        + ", " + str(report["range"]["days"]) + " days)",
        "pageviews " + str(t["pageviews"]) + change(t["pageviews"], p.get("pageviews"))
        + " | visitors " + str(t["visitors"]) + change(t["visitors"], p.get("visitors"))
        + " | visits " + str(t["visits"]) + change(t["visits"], p.get("visits")),
        "bounce rate " + fmt(None if t["bounce_rate"] is None else round(t["bounce_rate"] * 100), "%")
        + " | avg visit " + fmt(t["avg_visit_seconds"], "s") + " | views/visit " + fmt(t["views_per_visit"]),
    ]
    if p:
        lines.append("previous period: pageviews " + str(p["pageviews"]) + ", visitors " + str(p["visitors"])
                     + ", visits " + str(p["visits"]))
    titles = {"pages": "Top pages", "referrers": "Referrers", "channels": "Channels", "events": "Events",
              "countries": "Countries"}
    for key, title in titles.items():
        items = report["top"].get(key) or []
        lines.append("")
        lines.append(title + ":" + ("" if items else " none"))
        for item in items:
            lines.append("  " + str(item["count"]).rjust(7) + "  " + item["value"])
    if report.get("daily"):
        lines.append("")
        lines.append("Daily (" + report["range"]["timezone"] + "): date  pageviews  visits")
        for row in report["daily"]:
            lines.append("  " + row["date"] + "  " + str(row["pageviews"]).rjust(9) + "  " + str(row["visits"]).rjust(6))
    sig = report.get("pvuv_signals")
    if isinstance(sig, dict):
        period = sig.get("period") or "7d"
        q = sig.get("quality")
        if isinstance(q, dict):
            lines.append("")
            lines.append(
                "Traffic quality (PVUV " + period + "): clean " + str(q.get("clean", 0))
                + " | suspect " + str(q.get("suspect", 0))
                + " | bot " + str(q.get("bot", 0))
                + " | crawler " + str(q.get("crawler", 0))
                + " | invalid " + "{:.1%}".format(float(q.get("invalid_share") or 0.0))
            )
        al = sig.get("alerts") or []
        if al:
            lines.append("PVUV alerts (" + period + "):")
            for item in al:
                lines.append("  [" + str(item.get("severity") or "warning") + "] " + str(item.get("title") or "") + ": " + str(item.get("detail") or ""))
        cats = sig.get("bot_categories") or []
        if cats:
            lines.append("")
            lines.append("Crawler categories (" + period + "):")
            for c in cats:
                lines.append("  " + str(c.get("pv", 0)).rjust(7) + "  " + str(c.get("category") or ""))
        ed = sig.get("edge")
        if isinstance(ed, dict):
            lines.append("")
            if ed.get("available"):
                top_ua = ", ".join(a["user_agent"][:40] + "(" + str(a["requests"]) + ")" for a in (ed.get("top_agents") or [])[:5])
                first_d, last_d = ed.get("first_day"), ed.get("last_day")
                span = ""
                if first_d and last_d:
                    span = " [" + (first_d if first_d == last_d else first_d + ".." + last_d) + "]"
                lines.append(
                    "Cloudflare edge (PVUV " + period + span + "): html " + str(ed.get("html_requests", 0))
                    + " vs browser pv " + str(ed.get("pv", 0))
                    + " | gap " + str(ed.get("gap", 0))
                    + (" | top UA: " + top_ua if top_ua else "")
                )
            else:
                lines.append("Cloudflare edge (PVUV " + period + "): pending first daily pull")
    return "\n".join(lines)


def _local_day_buckets(start_ms, end_ms, zone):
    """Return [(YYYY-MM-DD, bucket_start_ms, bucket_end_exclusive_ms), ...] in the given IANA ZoneInfo."""
    cur_date = datetime.fromtimestamp(start_ms / 1000, tz=timezone.utc).astimezone(zone).date()
    end_date = datetime.fromtimestamp(max(start_ms, end_ms) / 1000, tz=timezone.utc).astimezone(zone).date()
    buckets = []
    while cur_date <= end_date:
        day_start = int(datetime.combine(cur_date, datetime.min.time(), tzinfo=zone).timestamp() * 1000)
        next_day_start = int(datetime.combine(cur_date + timedelta(days=1), datetime.min.time(), tzinfo=zone).timestamp() * 1000)
        lo = max(start_ms, day_start)
        hi = min(end_ms + 1, next_day_start)
        if lo < hi:
            buckets.append((cur_date.isoformat(), lo, hi))
        cur_date += timedelta(days=1)
    return buckets


def _rolling_pvuv_period(start_ms, end_ms, now_ms=None):
    """Map a rolling report window ending near 'now' to an exact PVUV REST period, else None."""
    if now_ms is None:
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
    if abs(now_ms - end_ms) > 5 * 60 * 1000:
        return None
    days_span = (end_ms - start_ms) / DAY_MS
    if 0.85 <= days_span <= 1.15:
        return "24h"
    if 6.85 <= days_span <= 7.15:
        return "7d"
    if 29.85 <= days_span <= 30.15:
        return "30d"
    if 89.85 <= days_span <= 90.15:
        return "90d"
    return None


def build_pvuv_report(client, website, start_ms, end_ms, limit=10, daily=False, tz_name="UTC", now_ms=None, include_signals=True):
    zone = ZoneInfo(tz_name)
    site_id = website["id"]

    def period_totals(s_ms, e_ms):
        tables = client.event_tables(s_ms, e_ms)
        if not tables:
            return totals({})
        unions = " UNION ALL ".join(
            f"SELECT event, visitor_id, session_id FROM {t} WHERE site_id = ? AND ts >= ? AND ts <= ? AND verdict NOT IN ('bot','crawler')"
            for t in tables
        )
        binds = []
        for _ in tables:
            binds.extend([site_id, s_ms, e_ms])
        ev = (client.sql(
            f"""SELECT
                  SUM(CASE WHEN event = 'pageview' THEN 1 ELSE 0 END) AS pageviews,
                  COUNT(DISTINCT CASE WHEN event = 'pageview' THEN visitor_id END) AS visitors,
                  COUNT(DISTINCT CASE WHEN event = 'pageview' THEN session_id END) AS visits
                FROM ({unions})""",
            binds,
        ) or [{}])[0]
        sess = (client.sql(
            """SELECT
                 COUNT(*) AS session_count,
                 SUM(CASE WHEN is_bounce = 1 THEN 1 ELSE 0 END) AS bounces,
                 SUM(CASE WHEN duration_ms > 0 THEN duration_ms
                          WHEN last_pageview_at IS NOT NULL AND last_pageview_at > started_at THEN last_pageview_at - started_at
                          ELSE 0 END) AS total_ms
               FROM sessions
               WHERE site_id = ? AND started_at >= ? AND started_at <= ? AND verdict NOT IN ('bot','crawler')""",
            [site_id, s_ms, e_ms],
        ) or [{}])[0]
        pv = int(ev.get("pageviews") or 0)
        vis = int(ev.get("visitors") or 0)
        visits = int(ev.get("visits") or 0)
        sess_n = int(sess.get("session_count") or 0)
        bounces = int(sess.get("bounces") or 0)
        total_sec = round(float(sess.get("total_ms") or 0) / 1000)
        return {
            "pageviews": pv,
            "visitors": vis,
            "visits": visits,
            "bounces": bounces,
            "total_seconds": total_sec,
            "bounce_rate": round(min(bounces, sess_n) / sess_n, 4) if sess_n else None,
            "avg_visit_seconds": round(total_sec / sess_n) if sess_n else None,
            "views_per_visit": round(pv / visits, 2) if visits else None,
        }

    span_ms = max(1, end_ms - start_ms)
    cur_totals = period_totals(start_ms, end_ms)
    prev_totals = period_totals(start_ms - span_ms - 1, start_ms - 1)

    report = {
        "schema": SCHEMA,
        "backend": "pvuv",
        "website": {"id": website["id"], "name": website.get("name"), "domain": website.get("domain")},
        "range": {"start": iso(start_ms, zone), "end": iso(end_ms, zone), "days": round((end_ms - start_ms) / DAY_MS, 2),
                  "timezone": tz_name},
        "totals": cur_totals,
        "previous_period": prev_totals,
        "top": {},
    }

    tables = client.event_tables(start_ms, end_ms)
    if tables:
        unions = " UNION ALL ".join(
            f"SELECT event, path, ref_domain, country, visitor_id, session_id, ts FROM {t} WHERE site_id = ? AND ts >= ? AND ts <= ? AND verdict NOT IN ('bot','crawler')"
            for t in tables
        )
        binds = []
        for _ in tables:
            binds.extend([site_id, start_ms, end_ms])

        def top_rows(sql_str, q_binds):
            rs = client.sql(sql_str, q_binds, limit=limit)
            return [{"value": "(none)" if r.get("k") in (None, "") else str(r["k"]), "count": int(r.get("c") or 0)} for r in rs]

        report["top"]["pages"] = top_rows(
            f"SELECT path AS k, COUNT(*) AS c FROM ({unions}) WHERE event = 'pageview' GROUP BY path ORDER BY c DESC LIMIT ?",
            [*binds, limit],
        )
        report["top"]["referrers"] = top_rows(
            f"SELECT ref_domain AS k, COUNT(*) AS c FROM ({unions}) WHERE event = 'pageview' AND ref_domain IS NOT NULL AND ref_domain != '' GROUP BY ref_domain ORDER BY c DESC LIMIT ?",
            [*binds, limit],
        )
        report["top"]["channels"] = top_rows(
            "SELECT COALESCE(channel, 'direct') AS k, COUNT(*) AS c FROM sessions WHERE site_id = ? AND started_at >= ? AND started_at <= ? AND verdict NOT IN ('bot','crawler') GROUP BY k ORDER BY c DESC LIMIT ?",
            [site_id, start_ms, end_ms, limit],
        )
        reserved = "'pageview','page_leave','page_pulse','outbound_click','identify','form_start','form_submit'"
        report["top"]["events"] = top_rows(
            f"SELECT event AS k, COUNT(*) AS c FROM ({unions}) WHERE event NOT IN ({reserved}) GROUP BY event ORDER BY c DESC LIMIT ?",
            [*binds, limit],
        )
        report["top"]["countries"] = top_rows(
            f"SELECT country AS k, COUNT(DISTINCT visitor_id) AS c FROM ({unions}) WHERE event = 'pageview' GROUP BY country ORDER BY c DESC LIMIT ?",
            [*binds, limit],
        )
        if daily:
            buckets = _local_day_buckets(start_ms, end_ms, zone)
            if buckets and tz_name.upper() != "UTC":
                case_parts = []
                case_binds = []
                for day_label, lo, hi in buckets:
                    case_parts.append("WHEN ts >= ? AND ts < ? THEN ?")
                    case_binds.extend([lo, hi, day_label])
                day_expr = "CASE " + " ".join(case_parts) + " END"
                d_rows = client.sql(
                    f"""SELECT d,
                               SUM(CASE WHEN event = 'pageview' THEN 1 ELSE 0 END) AS pv,
                               COUNT(DISTINCT CASE WHEN event = 'pageview' THEN session_id END) AS visits
                        FROM (SELECT {day_expr} AS d, event, session_id FROM ({unions}))
                        WHERE d IS NOT NULL
                        GROUP BY d ORDER BY d""",
                    [*case_binds, *binds],
                )
            else:
                d_rows = client.sql(
                    f"""SELECT strftime('%Y-%m-%d', ts / 1000, 'unixepoch') AS d,
                               SUM(CASE WHEN event = 'pageview' THEN 1 ELSE 0 END) AS pv,
                               COUNT(DISTINCT CASE WHEN event = 'pageview' THEN session_id END) AS visits
                        FROM ({unions}) GROUP BY d ORDER BY d""",
                    binds,
                )
            report["daily"] = [{"date": str(r["d"]), "pageviews": int(r.get("pv") or 0), "visits": int(r.get("visits") or 0)} for r in d_rows]
    else:
        for key, _ in DIMENSIONS:
            report["top"][key] = []
        if daily:
            report["daily"] = []
    if include_signals and hasattr(client, "site_signals"):
        period = _rolling_pvuv_period(start_ms, end_ms, now_ms=now_ms)
        if period:
            try:
                sig = client.site_signals(site_id, period=period, include_quality=True, limit=limit)
            except Exception:  # noqa: BLE001 - enrichment must never break SQL report
                sig = None
            if sig:
                report["pvuv_signals"] = sig
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--domain", help="Website domain registered in PVUV or Umami")
    target.add_argument("--website-id", help="PVUV site ID or Umami website UUID")
    parser.add_argument("--days", type=int, help="Last N days ending now (default 7)")
    parser.add_argument("--start", help="First day, YYYY-MM-DD (in --timezone)")
    parser.add_argument("--end", help="Last day, YYYY-MM-DD (in --timezone, inclusive)")
    parser.add_argument("--timezone", default="UTC", help="IANA time zone for day boundaries and --daily (default UTC)")
    parser.add_argument("--limit", type=int, default=10, help="Rows per dimension (default 10)")
    parser.add_argument("--daily", action="store_true", help="Add daily pageviews and visits")
    parser.add_argument("--backend", choices=["auto", "pvuv", "umami"], default="auto")
    parser.add_argument("--format", choices=["text", "json"], default="text")
    args = parser.parse_args()
    if args.days is not None and (args.start or args.end):
        parser.error("use --days or --start/--end, not both")
    try:
        start_ms, end_ms = date_range(args.days, args.start, args.end, zone=zone_for(args.timezone))
        pvuv_path = Path(__file__).resolve().parent / "pvuv_client.py"
        use_pvuv = False
        pmodule = None
        if args.backend in ("auto", "pvuv") and pvuv_path.is_file():
            pspec = importlib.util.spec_from_file_location("site_measure_pvuv", pvuv_path)
            pmodule = importlib.util.module_from_spec(pspec)
            pspec.loader.exec_module(pmodule)
            if pmodule.pvuv_configured():
                use_pvuv = True
            elif args.backend == "pvuv":
                raise ValueError("PVUV backend requested but credentials are missing")
        report = None
        if use_pvuv:
            client = pmodule.PvuvClient()
            website = None
            if args.website_id:
                rows_s = client.sql("SELECT site_id, name, allowed_domains FROM sites WHERE site_id = ?", [args.website_id])
                if rows_s:
                    doms = json.loads(rows_s[0].get("allowed_domains") or "[]")
                    website = {"id": rows_s[0]["site_id"], "name": rows_s[0]["name"], "domain": doms[0] if doms else args.website_id}
            else:
                website = client.find_site(args.domain)
            if website:
                report = build_pvuv_report(
                    client, website, start_ms, end_ms, max(1, args.limit), args.daily, args.timezone,
                    include_signals=not (args.start or args.end),
                )
            elif args.backend == "pvuv":
                raise ValueError("No PVUV site for " + (args.website_id or args.domain))
        if report is None:
            tool = load_tool()
            api = tool.Umami()
            website = find_website(api, tool, args.domain, args.website_id)
            report = build_report(api, website, start_ms, end_ms, max(1, args.limit), args.daily, args.timezone)
    except Exception as error:  # ApiError, ValueError, KeyError, OSError: one clear line, no stack trace
        print("Error: " + str(error), file=sys.stderr)
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2) if args.format == "json" else render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
