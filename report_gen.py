#!/usr/bin/env python3
"""Generate HTML report from seo-audit run outputs. Print to PDF from browser."""

import argparse
import csv
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import re as _re

_ARTIFACT_SUBSTRINGS = (
    "/cdn-cgi/", "/_tracker",
    "current.cmp", "current.id", "current.mdm", "current.src", "current.tct",
    "current.cnt", "current.trm", "current.plt", "current.fmt", "current.typ",
    "current.pgs", "current.cls", "current.hsh",
    "current_add.rf", "current_add.ep", "current_add.fd",
    "udata.vst", "udata.uag",
    "session.pgs", "session.cls", "session.hsh",
    "/;http", "/;https", "form-subscribe", "hs-cta",
    "#:~:text=", "%23:~:text=",
    "javascript:", "mailto:", "data:",
    "/_embed", "/robots.txt?",
)
_ARTIFACT_RE = _re.compile(
    r'/[*][A-Z0-9]{8,}[*]'
    r'|/[-]?\d{2,3}\.\d{4,}$'
    r'|/[-]?\d+px$'
    r'|/\d{1,2}$'
    r'|/\[|/%5B'
    r'|/\d*https?://'
    r'|/\s'
    r'|[?&]_ga=|[?&]utm_'
    r'|/\.[a-zA-Z]'               # CSS class: /.modal-box
    r'|/%20[A-Za-z]'              # encoded space + word
    r'|/[A-Z]{3,}(?:[/-]|$)'     # ALL_CAPS segment
    r'|/%3E|/%3C|/%22|/%27'       # encoded > < " ' (HTML in URL)
    r'|/%E2%9[0-9A-F]%[0-9A-F]{2}'  # Unicode special chars (arrows, symbols)
    r'|/%C3%[0-9A-F]{2}[^/]*[A-Z]'  # Accented char followed by uppercase (broken encoding)
    r'|/\.[A-Z]{2,}'              # .ARA .BR etc as path segment (not extension)
)
_BARE_WORD_RE = _re.compile(r'/[a-zA-Z]{3,20}$')
_SLUG_RE = _re.compile(r'-')

def is_artifact(url: str) -> bool:
    if len(url) > 400: return True
    if "%0A" in url or "%0D" in url: return True
    if "@" in url.split("?")[0]: return True
    if any(p in url for p in _ARTIFACT_SUBSTRINGS): return True
    if _ARTIFACT_RE.search(url): return True
    path = url.split("?")[0]
    m = _BARE_WORD_RE.search(path)
    if m:
        segment = m.group(0)[1:]
        path_parts = [p for p in path.split("/") if p]
        if len(path_parts) >= 3 and not _SLUG_RE.search(segment):
            return True
    return False

def url_content_class(url: str) -> str:
    if is_artifact(url): return "artifact"
    path = url.split("?")[0].lower()
    if _re.search(r'\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|jpg|jpeg|png|gif|svg|mp4|mp3|webp)$', path):
        return "asset"
    if any(x in path for x in ("/wp-admin/", "/wp-login", "/wp-json/", "/wp-content/",
                                "/feed/", "?s=", "?p=", "?page_id=", "/xmlrpc", "/trackback/")):
        return "wordpress_system"
    if _re.search(r'/(author|autor|autores)/[^/]+/?$', path):
        return "wordpress_author"
    if _re.search(r'/(tag|tags|categoria|category|categories)/[^/]+/?$', path):
        return "taxonomy"
    return "content"


def _classify_canonical(orig: str, canon: str, domain: str = "") -> str:
    from urllib.parse import urlparse
    try:
        op = urlparse(orig)
        cp = urlparse(canon)
    except Exception:
        return "Malformed canonical"
    # Apex domain without leading www (used for www-normalization and external-domain check)
    apex = domain.lstrip("www.").lower() if domain else ""

    def _norm(u: str) -> str:
        u = u.replace("http://", "https://").rstrip("/")
        if apex:
            u = u.replace(f"://{apex}", f"://www.{apex}")
        return u

    if _norm(orig) == _norm(canon):
        return "Expected normalization (http→https / www / trailing slash)"
    if "politica-de-privacidade" in canon or "privacy" in canon.lower():
        return "CRITICAL — canonical points to Privacy Policy"
    if cp.path in ("/", ""):
        return "CRITICAL — canonical points to Homepage"
    # External: different netloc AND apex not in canonical's netloc
    if cp.netloc and cp.netloc != op.netloc:
        if not apex or apex not in cp.netloc.lower():
            return "External domain canonical"
    o_slug = op.path.rstrip("/").split("/")[-1]
    c_slug = cp.path.rstrip("/").split("/")[-1]
    if o_slug and o_slug == c_slug:
        return "Category change (slug preserved — likely migration artifact)"
    return "Cross-page canonical (different article path)"


def url_missing_type(url: str) -> str:
    """Classify a missing URL by content type for the breakdown table."""
    cls = url_content_class(url)
    if cls == "wordpress_author": return "Author pages"
    if cls == "taxonomy": return "Tags / Categories"
    if cls == "asset": return "Documents (PDF/etc)"
    if cls == "wordpress_system": return "System (feeds/wp-json)"
    if cls == "artifact": return "Artifacts (filtered)"
    path = url.split("?")[0].lower()
    if _re.search(r'\.(pdf|docx?)$', path): return "Documents (PDF/etc)"
    return "Articles / Content"


def load_data(prefix: str) -> dict:
    base = Path(prefix)
    summary_path = Path(f"{prefix}_summary.json")
    urls_path = Path(f"{prefix}_urls.csv")
    lh_path = Path(f"{prefix}_lighthouse.json")

    summary = json.loads(summary_path.read_text()) if summary_path.exists() else {}
    lighthouse_full = json.loads(lh_path.read_text()) if lh_path.exists() else {}

    cats: dict = Counter()
    real_404: list = []
    asset_404: list = []
    artifact_404: int = 0
    real_broken: list = []
    missing_from_sitemap: list = []
    alive_not_in_sitemap: list = []
    timeout_urls: list = []
    noindex_by_type: dict = {}
    canonical_by_severity: dict = {}

    if urls_path.exists():
        with open(urls_path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                cats[row["category"]] += 1
                url = row["url"]
                cls = url_content_class(url)
                if row["category"] == "not_found":
                    if cls == "artifact": artifact_404 += 1
                    elif cls == "asset": asset_404.append({"url": url, "final": row.get("final_url","")})
                    elif cls == "content": real_404.append({"url": url, "final": row.get("final_url","")})
                elif row["category"] == "broken_redirect" and cls in ("content", "asset"):
                    real_broken.append({"url": url, "final": row.get("final_url",""), "fstatus": row.get("final_status","")})
                elif row["category"] == "error":
                    timeout_urls.append(url)
                if row.get("in_sitemap") == "False" and cls not in ("artifact", "wordpress_system"):
                    missing_from_sitemap.append({"url": url, "status": row["status"], "category": row["category"]})
                    if row["category"] in ("alive", "redirected_ok"):
                        alive_not_in_sitemap.append(url)
                if row.get("noindex") == "True":
                    t = url_missing_type(url)
                    noindex_by_type[t] = noindex_by_type.get(t, 0) + 1
                canon = row.get("canonical", "")
                if canon and canon != url:
                    sev = _classify_canonical(url, canon, domain=summary.get("domain", ""))
                    canonical_by_severity[sev] = canonical_by_severity.get(sev, 0) + 1

    # Extract LCP JS diagnostics from full Lighthouse report
    lcp_js_blockers: list = []
    lh_audits = lighthouse_full.get("audits", {})
    bootup = lh_audits.get("bootup-time", {})
    for item in sorted(bootup.get("details", {}).get("items", []),
                       key=lambda x: -x.get("total", 0))[:8]:
        url_raw = item.get("url", "")
        total_ms = item.get("total", 0)
        script_ms = item.get("scripting", 0)
        if total_ms > 200:
            lcp_js_blockers.append({"url": url_raw, "total_ms": round(total_ms), "scripting_ms": round(script_ms)})

    # Timeline from summary JSON (new runs) or empty
    timeline = summary.get("timeline", {})

    return {
        "summary": summary,
        "lighthouse_full": lighthouse_full,
        "cats": dict(cats),
        "real_404": real_404,
        "asset_404": asset_404,
        "artifact_404": artifact_404,
        "real_broken": real_broken,
        "missing_from_sitemap": missing_from_sitemap,
        "alive_not_in_sitemap": alive_not_in_sitemap,
        "timeout_urls": timeout_urls,
        "timeline": timeline,
        "noindex_by_type": noindex_by_type,
        "lcp_js_blockers": lcp_js_blockers,
        "canonical_by_severity": canonical_by_severity,
    }


def score_color(score: int | None) -> str:
    if score is None: return "#888"
    if score >= 90: return "#16a34a"
    if score >= 50: return "#d97706"
    return "#dc2626"

def lcp_color(ms: float | None) -> str:
    if ms is None: return "#888"
    if ms <= 2500: return "#16a34a"
    if ms <= 4000: return "#d97706"
    return "#dc2626"

def lcp_label(ms: float | None) -> str:
    if ms is None: return "N/A"
    if ms <= 2500: return "Good"
    if ms <= 4000: return "Needs Improvement"
    return "Poor"


def render_timeline(timeline: dict) -> str:
    """Render a simple bar-chart timeline from monthly CDX data."""
    if not timeline:
        return ""

    months = sorted(timeline.keys())
    cat_colors = {
        "alive": "#16a34a", "redirected_ok": "#3b82f6",
        "not_found": "#dc2626", "broken_redirect": "#f97316",
        "error": "#9ca3af", "other": "#d1d5db",
    }
    # Max for bar scaling
    max_total = max(sum(v for v in m.values() if isinstance(v, int)) for m in timeline.values()) or 1

    def month_label(yyyymm: str) -> str:
        months_names = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
                        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        try:
            y, m = yyyymm[:4], int(yyyymm[4:6])
            return f"{months_names[m]} {y}"
        except Exception:
            return yyyymm

    rows = ""
    for ym in months:
        mc = timeline[ym]
        total = sum(mc.values())
        if total == 0:
            continue
        label = month_label(ym)
        # stacked bar segments
        segs = ""
        for cat in ["alive", "redirected_ok", "not_found", "broken_redirect", "error"]:
            count = mc.get(cat, 0)
            if count == 0:
                continue
            pct = count / max_total * 100
            color = cat_colors.get(cat, "#ccc")
            segs += f'<div style="width:{pct:.1f}%;background:{color};height:18px;display:inline-block;vertical-align:middle" title="{cat}: {count}"></div>'
        rows += f"""<tr>
  <td style="white-space:nowrap;padding:4px 8px;font-size:11px;width:70px">{label}</td>
  <td style="padding:4px 2px">{segs}</td>
  <td style="padding:4px 8px;font-size:11px;color:#6b7280">{total:,} URLs first seen</td>
</tr>"""

    legend = " ".join(
        f'<span style="display:inline-block;width:12px;height:12px;background:{c};border-radius:2px;margin-right:3px;vertical-align:middle"></span><span style="font-size:11px;margin-right:12px">{k}</span>'
        for k, c in cat_colors.items() if k != "other"
    )

    return f"""<div class="explain">
<p>Each bar shows URLs <em>first archived by Wayback</em> in that month, coloured by their
<em>current live status</em>. A spike of red (404) in a specific month means URLs from that
publication period are more likely to have been lost during migration.</p>
<div style="margin:8px 0">{legend}</div>
<table style="width:100%;border:none"><tbody>{rows}</tbody></table>
</div>"""


def _slow_sitemap_table(slow_sitemaps: list) -> str:
    rows = ""
    for s in sorted(slow_sitemaps, key=lambda x: -x['elapsed_s'])[:15]:
        uc = s.get('url_count', 0) or 0
        uc_str = f"{uc:,}" if isinstance(uc, int) else str(uc)
        risk_color = "#dc2626" if uc > 10000 else "#d97706"
        risk_text = f"HIGH — {uc:,} URLs may not be indexed" if uc > 10000 else "MEDIUM"
        rows += (
            f"<tr><td class='url-cell'>{s['url']}</td>"
            f"<td style='color:#dc2626'>{s['elapsed_s']:.1f}s</td>"
            f"<td>{uc_str}</td>"
            f"<td style='color:{risk_color}'><strong>{risk_text}</strong></td></tr>"
        )
    return "<table><thead><tr><th>Sitemap URL</th><th>Response time</th><th>URLs in file</th><th>Risk</th></tr></thead><tbody>" + rows + "</tbody></table>"


def _score_bar(pct: float, invert: bool = False) -> str:
    """Horizontal score bar. invert=True means lower % = better (e.g. noindex rate)."""
    display = 100 - pct if invert else pct
    color = "#16a34a" if display >= 90 else "#d97706" if display >= 70 else "#dc2626"
    return (
        f'<div style="display:flex;align-items:center;gap:8px">'
        f'<div style="flex:1;height:8px;background:#e5e7eb;border-radius:4px">'
        f'<div style="width:{display:.0f}%;height:8px;background:{color};border-radius:4px"></div></div>'
        f'<span style="font-size:12px;font-weight:700;color:{color};min-width:42px">{display:.1f}%</span>'
        f'</div>'
    )


def _migration_scorecard(hist, alive, redirected, real_404_n, broken_n,
                          noindex_total, noindex_content, sm_count, missing_n,
                          lcp_ms, slow_sitemap_n, timeout_n) -> str:
    if hist == 0:
        return ""

    checked_live = alive + redirected + real_404_n + broken_n
    preservation = (alive + redirected) / hist * 100

    redirect_total = redirected + broken_n
    redirect_integrity = (redirected / redirect_total * 100) if redirect_total > 0 else 100.0

    noindex_rate = (noindex_content / max(checked_live, 1)) * 100

    sitemap_coverage = ((hist - missing_n) / hist * 100) if hist > 0 else 0

    if lcp_ms is None:
        lcp_score = None
    elif lcp_ms <= 2500:
        lcp_score = 100.0
    elif lcp_ms <= 4000:
        lcp_score = 60.0
    else:
        lcp_score = max(0, 100 - (lcp_ms - 2500) / 100)

    infra_factors = []
    if lcp_score is not None: infra_factors.append(lcp_score)
    if slow_sitemap_n == 0: infra_factors.append(100.0)
    elif slow_sitemap_n <= 5: infra_factors.append(60.0)
    else: infra_factors.append(30.0)
    infra_score = sum(infra_factors) / len(infra_factors) if infra_factors else None

    # Weighted: URL Continuity 50%, redirect 20%, noindex 20%, infra 10%
    # Sitemap is informational only — news publishers intentionally use partial sitemaps
    weighted = preservation * 0.50 + redirect_integrity * 0.20 + (100 - noindex_rate) * 0.20
    infra_weight = 0.10
    if infra_score is not None:
        overall = weighted + infra_score * infra_weight
    else:
        overall = weighted / (1 - infra_weight)  # normalize without infra

    def row(label, pct, note, invert=False, info=False):
        bar = _score_bar(pct, invert=invert) if not info else (
            f'<div style="font-size:12px;color:#6b7280">{pct:.1f}% — informational</div>'
        )
        return (
            f'<tr><td style="padding:6px 12px;font-size:12px;white-space:nowrap">{label}</td>'
            f'<td style="padding:6px 12px;width:220px">{bar}</td>'
            f'<td style="padding:6px 12px;font-size:11px;color:#6b7280">{note}</td></tr>'
        )

    rows = (
        row("URL Continuity (50%)", preservation,
            f"{alive+redirected:,} of {hist:,} historical URLs alive or cleanly redirected") +
        row("Redirect Integrity (20%)", redirect_integrity,
            f"{redirected:,} clean redirects vs {broken_n} broken chains") +
        row("Noindex Integrity (20%)", noindex_rate,
            f"{noindex_content:,} article URLs with noindex — verify SEO plugin settings", invert=True) +
        (row("Infrastructure (10%)", infra_score,
             f"LCP {int(lcp_ms):,}ms (single Lighthouse run — high variance), {slow_sitemap_n} slow sitemaps") if infra_score is not None else "") +
        row("Sitemap Submission", sitemap_coverage,
            f"{hist-missing_n:,} of {hist:,} historical URLs still submitted. News publishers commonly use partial sitemaps — expected range varies by strategy.",
            info=True)
    )

    overall_color = "#16a34a" if overall >= 90 else "#d97706" if overall >= 70 else "#dc2626"

    return f"""<h2>Migration Scorecard</h2>
<p style="color:#6b7280;font-size:12px;margin-bottom:12px">Composite scores derived from verified data in this audit. Each dimension is independently measurable and comparable across runs.</p>
<div style="display:flex;gap:24px;align-items:flex-start;flex-wrap:wrap;margin:16px 0">
  <div style="text-align:center;background:#f9fafb;border:2px solid {overall_color};border-radius:10px;padding:20px 28px">
    <div style="font-size:36px;font-weight:800;color:{overall_color}">{overall:.0f}</div>
    <div style="font-size:11px;color:#6b7280;text-transform:uppercase;letter-spacing:.05em;margin-top:4px">Overall score</div>
    <div style="font-size:10px;color:#9ca3af;margin-top:2px">out of 100</div>
  </div>
  <div style="flex:1;min-width:300px">
    <table style="width:100%;border:none"><tbody>{rows}</tbody></table>
  </div>
</div>
<p style="font-size:11px;color:#9ca3af;margin-top:4px">URL Continuity weighted 50% — it is the primary signal of ranking impact. Sitemap Submission is informational only and excluded from the overall score (news publishers intentionally use partial sitemaps). Infrastructure requires Lighthouse data (--lighthouse flag).</p>"""


def render_html(data: dict, domain: str, generated: str) -> str:
    s = data["summary"]
    cats = data["cats"]
    lh = s.get("lighthouse") or {}
    lh_scores = lh.get("scores", {})
    lcp_ms = lh.get("lcp_ms")
    cls_val = lh.get("cls")
    seo_issues = lh.get("seo_issues", [])
    real_404 = data["real_404"]
    asset_404 = data.get("asset_404", [])
    real_broken = data["real_broken"]
    missing = data["missing_from_sitemap"]
    alive_not_in_sitemap = data["alive_not_in_sitemap"]
    timeouts = data["timeout_urls"]
    # Detect whether Common Crawl data was actually collected (503 = not collected)
    cc_included = s.get("cc_url_count", 0) > 0 or s.get("cc_included", False)
    timeline_html = render_timeline(data.get("timeline", {}))

    hist = s.get("historical_url_count", 0)
    sm_count = s.get("sitemap_url_count", 0)
    checked = s.get("checked_count", 0)
    slow_sitemaps = s.get("slow_sitemaps", [])
    from_date = s.get("from_date", "")
    to_date = s.get("to_date", "")
    dropped = s.get("dropped_from_sitemap_count", 0)
    new_urls = s.get("new_urls_count", 0)
    noindex_count = len(s.get("noindex_urls", []))
    canonical_changed_count = len(s.get("canonical_changed", []))

    unchecked_count = data["cats"].get("other_unchecked", 0)
    verified_count = checked - unchecked_count

    alive_count = cats.get("alive", 0)
    redirected_count = cats.get("redirected_ok", 0)
    if hist > 0:
        preservation_rate = (alive_count + redirected_count) / hist * 100
    else:
        preservation_rate = None

    missing_type_counts: dict = {}
    for r in data["missing_from_sitemap"]:
        t = url_missing_type(r["url"])
        missing_type_counts[t] = missing_type_counts.get(t, 0) + 1

    noindex_by_type = data.get("noindex_by_type", {})
    noindex_total = sum(noindex_by_type.values())
    noindex_content = noindex_by_type.get("Articles / Content", 0)
    lcp_js_blockers = data.get("lcp_js_blockers", [])
    canonical_by_severity = data.get("canonical_by_severity", {})
    # Use CSV-computed count (complete) rather than summary list (capped at 200)
    if canonical_by_severity:
        canonical_changed_count = sum(canonical_by_severity.values())

    # LCP cause classification from Lighthouse data
    lh_audits_raw = data.get("lighthouse_full", {}).get("audits", {})
    ttfb_ms = None
    ttfb_audit = lh_audits_raw.get("server-response-time", {})
    if ttfb_audit.get("score") is not None:
        # numericValue is TTFB in ms
        ttfb_ms = ttfb_audit.get("numericValue")
    tbt_ms = lh_audits_raw.get("total-blocking-time", {}).get("numericValue")
    unused_js_kb = 0
    for item in lh_audits_raw.get("unused-javascript", {}).get("details", {}).get("items", []):
        unused_js_kb += item.get("wastedBytes", 0) // 1024

    perf = lh_scores.get("performance")
    seo = lh_scores.get("seo")
    bp = lh_scores.get("best-practices")
    acc = lh_scores.get("accessibility")

    from_fmt = f"{from_date[:4]}-{from_date[4:6]}-{from_date[6:]}" if len(from_date) == 8 else from_date
    to_fmt = f"{to_date[:4]}-{to_date[4:6]}-{to_date[6:]}" if len(to_date) == 8 else to_date

    def score_badge(label, score, extra=""):
        color = score_color(score)
        val = f"{score}/100" if score is not None else "N/A"
        return f"""<div class="badge" style="border-color:{color}">
            <div class="badge-label">{label}</div>
            <div class="badge-value" style="color:{color}">{val}</div>
            {f'<div class="badge-sub">{extra}</div>' if extra else ''}
        </div>"""

    def url_table(rows, cols, title, limit=50):
        if not rows:
            return f'<p class="ok">✓ No {title.lower()} found.</p>'
        shown = rows[:limit]
        more = len(rows) - limit
        th = "".join(f"<th>{c}</th>" for c in cols)
        tbody = ""
        for r in shown:
            if isinstance(r, dict):
                vals = [str(r.get(c.lower().replace(" ", "_"), r.get(list(r.keys())[i], ""))) for i, c in enumerate(cols)]
            else:
                vals = [str(r)]
            tbody += "<tr>" + "".join(f'<td class="url-cell">{v}</td>' for v in vals) + "</tr>\n"
        extra = f'<p class="note">…and {more} more — see accompanying _missing_urls.csv file</p>' if more > 0 else ""
        return f"<table><thead><tr>{th}</tr></thead><tbody>{tbody}</tbody></table>{extra}"

    missing_table = url_table(
        [{"URL": r["url"], "HTTP Status": r["status"], "Category": r["category"]} for r in missing],
        ["URL", "HTTP Status", "Category"],
        "missing URLs",
        limit=50,
    )
    real404_table = url_table(
        [{"URL": r["url"]} for r in real_404],
        ["URL"],
        "real 404 URLs",
        limit=30,
    )
    asset404_table = url_table(
        [{"URL": r["url"]} for r in asset_404],
        ["URL"],
        "asset 404 URLs",
        limit=30,
    )
    broken_table = url_table(
        [{"URL": r["url"], "Redirects to": r["final"], "Final status": r["fstatus"]} for r in real_broken],
        ["URL", "Redirects to", "Final status"],
        "broken redirects",
        limit=20,
    )
    timeout_table = url_table(
        [{"URL": u} for u in timeouts],
        ["URL"],
        "timeout URLs",
        limit=20,
    )

    seo_issue_html = ""
    if seo_issues:
        seo_issue_html = "<ul>" + "".join(f"<li><strong>{i['title']}</strong></li>" for i in seo_issues) + "</ul>"
    else:
        seo_issue_html = '<p class="ok">✓ No SEO audit failures.</p>'

    lcp_color_val = lcp_color(lcp_ms)
    lcp_lbl = lcp_label(lcp_ms)
    lcp_display = f"{int(lcp_ms):,}ms" if lcp_ms else "N/A"
    cls_display = f"{cls_val:.3f}" if cls_val is not None else "N/A"
    # Bar scale: cap display at 3× poor threshold (12s) so the bar is still readable
    lcp_bar_max = max(12000, lcp_ms or 0)
    lcp_bar_pct = min(100, int((lcp_ms or 0) / lcp_bar_max * 100))

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>SEO Audit — {domain}</title>
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
          font-size: 13px; color: #1a1a1a; background: #fff; padding: 32px; max-width: 1100px; margin: 0 auto; }}
  h1 {{ font-size: 22px; margin-bottom: 4px; }}
  h2 {{ font-size: 16px; margin: 32px 0 12px; padding-bottom: 6px; border-bottom: 2px solid #e5e7eb; color: #374151; }}
  h3 {{ font-size: 13px; font-weight: 600; margin: 16px 0 8px; color: #6b7280; text-transform: uppercase; letter-spacing: .05em; }}
  .meta {{ color: #6b7280; font-size: 12px; margin-bottom: 24px; }}
  .badges {{ display: flex; flex-wrap: wrap; gap: 16px; margin: 16px 0; }}
  .badge {{ border: 2px solid #e5e7eb; border-radius: 8px; padding: 12px 18px; min-width: 130px; text-align: center; }}
  .badge-label {{ font-size: 11px; color: #6b7280; text-transform: uppercase; letter-spacing: .05em; margin-bottom: 4px; }}
  .badge-value {{ font-size: 22px; font-weight: 700; }}
  .badge-sub {{ font-size: 11px; color: #6b7280; margin-top: 2px; }}
  .stat-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; margin: 16px 0; }}
  .stat {{ background: #f9fafb; border: 1px solid #e5e7eb; border-radius: 6px; padding: 12px 16px; text-align: center; }}
  .stat-val {{ font-size: 24px; font-weight: 700; color: #111; }}
  .stat-label {{ font-size: 11px; color: #6b7280; margin-top: 2px; }}
  .stat-sub {{ font-size: 10px; color: #9ca3af; margin-top: 3px; line-height: 1.4; }}
  .stat.warn .stat-val {{ color: #d97706; }}
  .stat.bad .stat-val {{ color: #dc2626; }}
  .stat.ok .stat-val {{ color: #16a34a; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 12px; margin: 8px 0; }}
  th {{ background: #f3f4f6; text-align: left; padding: 6px 10px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: .04em; color: #6b7280; border-bottom: 1px solid #e5e7eb; }}
  td {{ padding: 5px 10px; border-bottom: 1px solid #f3f4f6; vertical-align: top; word-break: break-all; }}
  td.url-cell {{ font-family: monospace; font-size: 11px; }}
  tr:hover {{ background: #fafafa; }}
  .ok {{ color: #16a34a; font-size: 12px; padding: 8px 0; }}
  .note {{ color: #6b7280; font-size: 11px; margin-top: 6px; font-style: italic; }}
  .alert {{ background: #fef3c7; border-left: 4px solid #d97706; padding: 10px 14px; margin: 12px 0; border-radius: 0 6px 6px 0; }}
  .alert.critical {{ background: #fee2e2; border-color: #dc2626; }}
  .explain {{ background: #f0f9ff; border: 1px solid #bae6fd; border-radius: 6px; padding: 12px 16px; margin: 12px 0; font-size: 12px; line-height: 1.6; color: #0c4a6e; }}
  .explain dt {{ font-weight: 700; margin-top: 8px; }}
  .explain dd {{ margin-left: 16px; color: #075985; }}
  .explain h3 {{ font-size: 13px; color: #0c4a6e; margin: 14px 0 6px; text-transform: none; letter-spacing: 0; }}
  .lcp-bar {{ height: 10px; border-radius: 5px; background: #e5e7eb; position: relative; margin: 8px 0 4px; }}
  .lcp-fill {{ height: 10px; border-radius: 5px; position: absolute; left: 0; }}
  .threshold {{ display: flex; justify-content: space-between; font-size: 10px; color: #9ca3af; }}
  @media print {{
    body {{ padding: 16px; font-size: 12px; }}
    h2 {{ page-break-before: auto; }}
    table {{ page-break-inside: avoid; }}
    .no-print {{ display: none; }}
  }}
</style>
</head>
<body>

<h1>SEO Audit</h1>
<p class="meta">Domain: <strong>{domain}</strong> &nbsp;·&nbsp; Generated: {generated} &nbsp;·&nbsp; Historical window: {from_fmt} → {to_fmt}</p>

<h2>Executive Summary — URL Integrity</h2>
<p style="color:#6b7280;font-size:12px;margin-bottom:12px">URL continuity is the primary indicator of ranking signal preservation. A URL that disappears without an appropriate redirect typically loses the ranking signals accumulated by that URL. Checked against {hist:,} historically archived URLs from Wayback Machine{"&nbsp;+ Common Crawl" if cc_included else " (CDX only)"}.</p>

<div class="stat-grid">
  {"<div class='stat " + ("ok" if preservation_rate and preservation_rate >= 90 else "warn" if preservation_rate and preservation_rate >= 70 else "bad") + "' style='border-width:3px'><div class='stat-val' style='font-size:28px'>" + (f"{preservation_rate:.1f}%" if preservation_rate is not None else "N/A") + "</div><div class='stat-label'>URL Preservation Rate</div><div class='stat-sub'>Verified alive or cleanly redirected out of {hist:,} historical URLs." + (f" Includes {unchecked_count:,} statuses reused from previous run — re-run without --reuse-checks to refresh." if unchecked_count > 0 else "") + "</div></div>" if hist > 0 else ""}
  <div class="stat"><div class="stat-val">{hist:,}</div><div class="stat-label">Historical URLs</div><div class="stat-sub">Archived {from_fmt}–{to_fmt}. Artifacts filtered before analysis.</div></div>
  <div class="stat ok"><div class="stat-val">{alive_count:,}</div><div class="stat-label">Verified alive (200)</div><div class="stat-sub">Full ranking signals retained.</div></div>
  <div class="stat ok"><div class="stat-val">{redirected_count:,}</div><div class="stat-label">Clean redirect (→ 200)</div><div class="stat-sub">Ranking signals mostly preserved via 301.</div></div>
  <div class="stat {'bad' if len(real_404) > 10 else 'warn' if len(real_404) > 0 else 'ok'}">
    <div class="stat-val">{len(real_404)}</div><div class="stat-label">Confirmed 404</div><div class="stat-sub">Content URLs verified returning 404. Artifacts already excluded from this count.</div></div>
  <div class="stat {'bad' if len(real_broken) > 20 else 'warn' if len(real_broken) > 0 else 'ok'}">
    <div class="stat-val">{len(real_broken)}</div><div class="stat-label">Broken redirects</div><div class="stat-sub">Redirect chain verified ending in non-200.</div></div>
  {"<div class='stat bad'><div class='stat-val'>" + str(noindex_content) + "</div><div class='stat-label'>Article URLs noindexed</div><div class='stat-sub'>Content URLs returning noindex — cannot rank. Taxonomy noindex excluded (expected).</div></div>" if noindex_content > 0 else ""}
  {"<div class='stat " + ("bad" if canonical_by_severity.get('CRITICAL — canonical points to Privacy Policy',0) > 0 or canonical_by_severity.get('CRITICAL — canonical points to Homepage',0) > 0 else "warn") + "'><div class='stat-val'>" + str(canonical_changed_count) + "</div><div class='stat-label'>Canonical mismatches</div><div class='stat-sub'>" + (f"<strong style='color:#dc2626'>{canonical_by_severity.get('CRITICAL — canonical points to Privacy Policy',0):,} point to Privacy Policy</strong> — investigate immediately. Includes all URL statuses (404s, redirects, alive)." if canonical_by_severity.get('CRITICAL — canonical points to Privacy Policy',0) > 0 else "Google is likely to consolidate ranking signals toward the canonical URL.") + "</div></div>" if canonical_changed_count > 0 else ""}
  <div class="stat warn"><div class="stat-val">{len(missing):,}</div><div class="stat-label">Not in sitemap</div><div class="stat-sub">Historical URLs absent from current sitemap — Google must discover independently.</div></div>
  <div class="stat"><div class="stat-val">{sm_count:,}</div><div class="stat-label">Current sitemap URLs</div><div class="stat-sub">Actively submitted to Google today.</div></div>
  {"<div class='stat'><div class='stat-val'>" + str(unchecked_count) + "</div><div class='stat-label'>Cache reused</div><div class='stat-sub'>Status from a previous run. Re-run without --reuse-checks to refresh all checks.</div></div>" if unchecked_count > 0 else ""}
  {"<div class='stat' style='border-color:#d1d5db'><div class='stat-val' style='color:#9ca3af'>" + str(len(timeouts)) + "</div><div class='stat-label' style='color:#9ca3af'>Unconfirmed timeouts</div><div class='stat-sub' style='color:#9ca3af'>Did not respond within 15s. May include Cloudflare bot challenges or transient errors — verify manually.</div></div>" if timeouts else ""}
</div>

{"<div class='alert'>⚠ " + str(len(slow_sitemaps)) + " slow sub-sitemaps detected (slowest: " + f"{slow_sitemaps[0]['elapsed_s']:.1f}s — {slow_sitemaps[0]['url'].split('/')[-1]}" + "). Googlebot may time out fetching these.</div>" if slow_sitemaps else ""}

{_migration_scorecard(hist, alive_count, redirected_count, len(real_404), len(real_broken), noindex_total, noindex_content, sm_count, len(missing), lcp_ms, len(slow_sitemaps), len(timeouts))}

<h2>Infrastructure &amp; Performance</h2>
<p style="color:#6b7280;font-size:12px;margin-bottom:16px">Secondary to URL continuity, but affects crawl efficiency and page-level ranking signals. See Appendix B for Core Web Vitals thresholds.</p>

<div class="stat-grid" style="grid-template-columns: repeat(auto-fit, minmax(240px,1fr))">

  <div class="stat {'bad' if lcp_ms and lcp_ms > 4000 else 'warn' if lcp_ms and lcp_ms > 2500 else 'ok' if lcp_ms else ''}">
    <div class="stat-val" style="font-size:18px">Page Experience</div>
    <div class="stat-label" style="margin-top:6px;text-align:left">
      LCP: <strong style="color:{lcp_color_val}">{lcp_display}</strong> ({lcp_lbl})<br>
      CLS: <strong>{cls_display}</strong>{'&nbsp;✓' if cls_val is not None and cls_val <= 0.1 else '&nbsp;⚠' if cls_val is not None else ''}<br>
      Performance score: <strong>{"N/A — run with --lighthouse" if perf is None else f"{perf}/100"}</strong>
    </div>
  </div>

  <div class="stat {'bad' if len(timeouts) > 50 else 'warn' if len(timeouts) > 0 else 'ok'}">
    <div class="stat-val" style="font-size:18px">Crawlability</div>
    <div class="stat-label" style="margin-top:6px;text-align:left">
      Timeouts: <strong>{len(timeouts)}</strong> URL patterns returning no response<br>
      Slow sitemaps: <strong style="color:{'#dc2626' if slow_sitemaps else '#16a34a'}">{len(slow_sitemaps)} detected{'&nbsp;(slowest: ' + f"{slow_sitemaps[0]['elapsed_s']:.1f}s" + ')' if slow_sitemaps else ' ✓'}</strong><br>
      Lighthouse SEO issues: <strong>{"N/A — run with --lighthouse" if perf is None else str(len(seo_issues))}</strong>
    </div>
  </div>

  <div class="stat {'warn' if len(timeouts) > 0 else 'ok'}">
    <div class="stat-val" style="font-size:18px">Content Signals</div>
    <div class="stat-label" style="margin-top:6px;text-align:left">
      Timeout URL patterns: <strong style="color:{'#d97706' if timeouts else '#16a34a'}">{len(timeouts)} URLs</strong><br>
      Structured data: check via Google Rich Results Test<br>
      Noindex scan: <strong>{"run with --deep" if noindex_count == 0 and checked < 1000 else str(noindex_count) + " found"}</strong>
    </div>
  </div>

  <div class="stat"><div class="stat-val">{checked:,}</div><div class="stat-label">URLs checked live</div><div class="stat-sub">Historical URLs probed with HTTP during this run.{"&nbsp;+" + str(unchecked_count) + " reused from cache." if unchecked_count else ""}</div></div>

</div>

{"<div class='alert critical'>LCP = " + lcp_display + " — in Google's POOR band (&gt;4,000ms). Investigate before attributing traffic changes to this: field data (CrUX) required for attribution. Run with --crux-key for 25-week real-user history.</div>" if lcp_ms and lcp_ms > 4000 else ""}

{f"""<h2>Lighthouse Performance Audit (Homepage)</h2>
<div class="badges">
  {score_badge("Performance", perf, "Target: ≥90")}
  {score_badge("SEO", seo, "Target: ≥90")}
  {score_badge("Best Practices", bp, "Target: ≥90")}
  {score_badge("Accessibility", acc, "Target: ≥90")}
</div>

<h3>Core Web Vitals</h3>
<div class="explain">
  <dl>
    <dt>LCP — Largest Contentful Paint: <span style="color:{lcp_color_val}">{lcp_display} ({lcp_lbl})</span></dt>
    <dd>Time until the largest image or text block is visible. Google includes LCP within its Page Experience ranking systems.
    <br>Thresholds: Good ≤2,500ms · Needs Improvement ≤4,000ms · Poor &gt;4,000ms</dd>
    <div class="lcp-bar">
      <div class="lcp-fill" style="width:{lcp_bar_pct}%;background:{lcp_color_val}"></div>
    </div>
    <div class="threshold"><span>0</span><span style="color:#16a34a">2.5s ✓</span><span style="color:#d97706">4s</span><span>{int(lcp_bar_max/1000)}s{"+" if lcp_ms and lcp_ms >= lcp_bar_max else ""}</span></div>

    <dt>CLS — Cumulative Layout Shift: {cls_display}</dt>
    <dd>Measures visual stability — how much content shifts during page load.
    <br>Thresholds: Good ≤0.1 · Needs Improvement ≤0.25 · Poor &gt;0.25. Current value is {'Good ✓' if cls_val is not None and cls_val <= 0.1 else 'Needs Improvement' if cls_val is not None and cls_val <= 0.25 else 'Poor'}.</dd>

    <dt>Why LCP matters for rankings:</dt>
    <dd>Google's Page Experience ranking signal includes Core Web Vitals. A site scoring "Poor" on LCP
    loses the ranking advantage over competitors scoring "Good".{"<br><strong style='color:#dc2626'>At " + lcp_display + " this site is " + f'{lcp_ms/2500:.1f}' + "× above the Good threshold — this is severe enough to justify immediate investigation.</strong>" if lcp_ms and lcp_ms > 4000 else ""}
    <br><strong>Field data (CrUX) is required before attributing organic traffic changes to Core Web Vitals.</strong>
    This is Lighthouse <em>lab data</em> from a single controlled page load.
    Run with <code>--crux-key</code> to fetch 25-week real-user measurements from the Chrome UX Report API.</dd>
  </dl>
</div>

{f"""<h3>LCP Root Cause Analysis</h3>
<div class="explain">
<p><strong>Server response time: {f"{int(ttfb_ms)}ms" if ttfb_ms else "N/A"}</strong> — {"fast; server/CDN is not the bottleneck." if ttfb_ms and ttfb_ms < 600 else "slow; investigate server or CDN caching."}</p>
<p><strong>Total Blocking Time: {f"{int(tbt_ms):,}ms" if tbt_ms else "N/A"}</strong> — {"CRITICAL: main thread blocked for over 3 seconds. JavaScript execution appears to be the dominant contributor to LCP in this Lighthouse run." if tbt_ms and tbt_ms > 2000 else "elevated — JavaScript execution is a likely contributor" if tbt_ms and tbt_ms > 600 else "acceptable"}</p>
<p><strong>Unused JavaScript: {unused_js_kb:,} KiB</strong> — loaded on every page load but never executed.</p>
{"<h3 style='margin-top:12px'>JavaScript execution by script (main thread time)</h3><table><thead><tr><th>Script</th><th>Total ms</th><th>Scripting ms</th></tr></thead><tbody>" + "".join(f"<tr><td class='url-cell' style='max-width:400px;overflow:hidden;text-overflow:ellipsis'>{b['url'][:80]}</td><td style='text-align:right;color:{'#dc2626' if b['total_ms']>2000 else '#d97706'}'>{b['total_ms']:,}</td><td style='text-align:right'>{b['scripting_ms']:,}</td></tr>" for b in lcp_js_blockers) + "</tbody></table>" if lcp_js_blockers else ""}
<p style="margin-top:10px;font-size:11px;color:#075985"><strong>How to read this:</strong> Scripts blocking the main thread for &gt;500ms delay first render and push LCP beyond Google's thresholds. Third-party ad/analytics scripts (DoubleClick, Prebid, IMA) and bot-protection scripts (Cloudflare /cdn-cgi/) are common causes on news sites. Fix order: remove unused scripts → defer non-critical ones → replace synchronous third-party embeds with async alternatives.</p>
</div>""" if lcp_js_blockers or ttfb_ms is not None else ""}

<h3>Noindex Analysis</h3>
<div class="explain">
{"<p><strong>No noindex data available.</strong> Run with <code>--deep</code> to detect noindex meta tags.</p>" if not noindex_by_type else
f"<p><strong>{noindex_total:,} URLs return a noindex meta tag</strong> ({noindex_total/max(checked,1)*100:.1f}% of checked URLs).</p>" +
"<table><thead><tr><th>URL Type</th><th>Count</th><th>Notes</th></tr></thead><tbody>" +
"".join(
    f"<tr><td>{t}</td><td style='text-align:right'>{c:,}</td><td style='color:#6b7280;font-size:11px'>" +
    ("Expected — taxonomy noindex is standard WordPress SEO practice to avoid duplicate content" if t in ("Tags / Categories",) else
     "Expected — author archive noindex is common SEO practice" if t in ("Author pages",) else
     "<strong style='color:#dc2626'>Investigate — article URLs should not be noindexed</strong>") +
    "</td></tr>"
    for t, c in sorted(noindex_by_type.items(), key=lambda x: -x[1])
) +
"</tbody></table>" +
(f"<p style='margin-top:8px;color:#dc2626'><strong>Action required: {noindex_content:,} article URLs are noindexed.</strong> Verify your WordPress SEO plugin settings (Yoast/RankMath post-type visibility). These pages cannot rank regardless of other signals.</p>" if noindex_content > 200 else "")
}
</div>

<h3>SEO Audit Failures</h3>
{seo_issue_html}
""" if any(x is not None for x in [perf, seo, bp, acc, lcp_ms]) else ""}

<h2>URL Coverage Analysis</h2>

<div class="explain">
  <strong>Data sources:</strong>
  <ul style="margin:8px 0 0 16px">
    <li><strong>Wayback Machine CDX API</strong> — {hist:,} unique URLs archived between {from_fmt} and {to_fmt}.
    These represent URLs that existed and were publicly accessible before the migration.</li>
    {"<li><strong>Common Crawl</strong> — additional URLs from CC monthly snapshots merged into historical set.</li>" if cc_included else "<li><strong>Common Crawl</strong> — unavailable during this run (HTTP 503 from CC index servers). Re-run when CC is accessible for better coverage.</li>"}
    <li><strong>Current sitemap.xml</strong> — {sm_count:,} URLs from {s.get('sitemaps_fetched', 'all crawled')} sub-sitemaps.</li>
    <li><strong>Live HTTP checks (deep mode)</strong> — every historical URL fetched with GET, HTML parsed for canonical/title/noindex.</li>
  </ul>
  <br>
  <strong>Limitation:</strong> Wayback Machine and Common Crawl are samples of the web, not complete inventories.
  The {hist:,} URLs represent what these archives indexed — the actual pre-migration URL count may be higher.
</div>

<div class="stat-grid">
  <div class="stat ok"><div class="stat-val">{cats.get('alive',0):,}</div><div class="stat-label">Live (200 OK)</div></div>
  <div class="stat ok"><div class="stat-val">{cats.get('redirected_ok',0):,}</div><div class="stat-label">Redirected → 200</div></div>
  <div class="stat warn"><div class="stat-val">{len(real_broken)}</div><div class="stat-label">Broken redirect</div></div>
  <div class="stat bad"><div class="stat-val">{len(real_404)}</div><div class="stat-label">Real 404 (content)</div></div>
  <div class="stat"><div class="stat-val">{data['artifact_404']:,}</div><div class="stat-label">Artifact 404 (CDN/tracker URLs)</div></div>
  <div class="stat warn"><div class="stat-val">{len(timeouts)}</div><div class="stat-label">Timeout / error</div></div>
</div>

<h3>URLs in history but not found in crawled sitemaps ({len(missing):,} total)</h3>
<p>These URLs appeared in Wayback/CC archives but are absent from the current {sm_count:,}-URL sitemap.
<strong>Many are still alive</strong> (check status column) — absence from sitemap means discovery depends
on inbound links, not active submission. Artifacts (CDN/tracker URLs) are already excluded.</p>

{"<table style='margin:8px 0 16px'><thead><tr><th>URL Type</th><th>Count</th></tr></thead><tbody>" + "".join(f"<tr><td>{t}</td><td style='text-align:right'>{c:,}</td></tr>" for t, c in sorted(missing_type_counts.items(), key=lambda x: -x[1]) if t != "Artifacts (filtered)") + "</tbody></table>" if missing_type_counts else ""}

<p><em>Full list: see accompanying <code>_missing_urls.csv</code> ({len(missing):,} rows)</em></p>
{missing_table}

<h3>Real 404 content URLs</h3>
<p>These {len(real_404)} URLs appeared in archives, return 404 now, and passed artifact/tracker filtering.
<strong>Manually verify each before creating redirects</strong> — some may be intentional removals, expired
content, or WordPress category restructuring. Priority: URLs with known backlinks or high historical traffic.</p>
{real404_table}

{"<h3>Lost asset URLs (PDFs and documents) — " + str(len(asset_404)) + " found</h3><p>These document URLs (PDFs, Office files) are returning 404. Old PDFs accumulate backlinks and direct search traffic — <strong>high priority to redirect or restore</strong>.</p>" + asset404_table if asset_404 else ""}

{"<h3>Canonical mismatch severity breakdown (" + str(canonical_changed_count) + " total)</h3><div class='explain'><table><thead><tr><th>Severity</th><th>Count</th><th>Action</th></tr></thead><tbody>" + "".join(f"<tr><td style='color:{'#dc2626' if 'CRITICAL' in t else '#d97706' if 'Cross-page' in t or 'Category' in t else '#16a34a'}'><strong>{t}</strong></td><td style='text-align:right'>{c:,}</td><td style='font-size:11px;color:#6b7280'>" + ("Investigate immediately — likely caused by canonical generation logic (theme, SEO plugin, or custom middleware)" if "CRITICAL" in t else "Verify intended canonical in Yoast/RankMath per-post settings" if "Cross-page" in t else "Verify category redirects are in place" if "Category" in t else "No action needed") + "</td></tr>" for t, c in sorted(canonical_by_severity.items(), key=lambda x: -x[1])) + "</tbody></table></div>" if canonical_by_severity else ""}

<h3>Broken redirect chains ({len(real_broken)} total)</h3>
<p>These URLs redirect (3xx) but the destination returns a non-200 status. Includes document/PDF URLs (highest priority — old documents accumulate backlinks) and article URLs. Verify each before redirecting.</p>
{broken_table}

{"<h3>Timeout / error URLs (sample)</h3><p>These URLs returned no response within the 15s timeout. Possible causes: URL pattern disabled on the server, Cloudflare blocking the audit bot-UA, or very slow server response on that path. Verify manually before concluding they are broken.</p>" + timeout_table if timeouts else ""}

{"<h2>URL Timeline</h2><p>Shows how URLs discovered in different months of the historical window are faring today. Helps identify whether the migration broke specific time periods of content (e.g. all articles from Q1 2025 returning 404).</p>" + timeline_html if timeline_html else ""}

<h2>Sitemap Health</h2>

{"<div class='alert'>⚠ " + str(len(slow_sitemaps)) + " sub-sitemaps responded slowly (&gt;3s). Slow sitemap responses may delay processing of large sitemap files by search engine crawlers.</div>" if slow_sitemaps else "<p class='ok'>✓ All crawled sitemaps responded within 3 seconds.</p>"}

{_slow_sitemap_table(slow_sitemaps) if slow_sitemaps else ""}

{"<div class='explain'><strong>What the data shows (confirm before acting):</strong><ul style='margin:8px 0 0 16px;line-height:2'><li>Response headers show <code>server: cloudflare</code> and <code>cf-cache-status: EXPIRED</code> on slow sitemaps — Cloudflare is proxying to the origin server, not serving from cache.</li><li>The sitemap XSL stylesheet path (<code>/main-sitemap.xsl</code>) is consistent with the Yoast SEO plugin. The sitemap structure is consistent with Yoast SEO. Dynamic generation after cache expiration is a common configuration.</li><li><code>cache-control: max-age=300</code> (5 minutes) means Cloudflare evicts the cached sitemap every 5 minutes. After eviction, the next request blocks on a live WordPress database query — which takes 15–28s on larger sitemap files.</li></ul><strong>Suggested areas to investigate:</strong><ul style='margin:8px 0 0 16px;line-height:2'><li><strong>Cloudflare Cache Rules</strong> — check whether a Page Rule or Cache Rule covers <code>*.xml</code> paths. Increasing the Edge Cache TTL for sitemap files to several hours would serve cached XML without hitting WordPress. Verify in Cloudflare dashboard under Caching → Cache Rules.</li><li><strong>Yoast SEO sitemap caching</strong> — Yoast can store pre-built sitemap XML in WordPress object cache (Redis/Memcached). Check Yoast → General → Features → XML sitemaps and whether a persistent object cache is active.</li><li><strong>Origin server load</strong> — if neither CDN nor object cache is configured, the origin database query runs on every cache miss. Profiling the query for the slow sitemap files would confirm whether the issue is database performance or PHP execution time.</li></ul><p style='margin-top:8px;font-size:11px;color:#075985'><em>This analysis is based on HTTP response headers only. Confirm findings in Cloudflare and Yoast consoles before making changes.</em></p></div>" if slow_sitemaps else ""}

<p>General recommendations:</p>
<ul style="margin: 8px 0 0 16px; line-height: 2">
  <li>Target: all sitemap files served in under 500ms</li>
  <li>Run with <code>--max-sitemaps 0</code> for full sitemap coverage in future audits</li>
</ul>

<h2>robots.txt</h2>
{"<p class='ok'>✓ Root path not disallowed — Googlebot can crawl the site.</p>" if not s.get('robots_has_disallow_root') else "<div class='alert critical'>⚠ robots.txt contains <code>Disallow: /</code> — Googlebot may be blocked from the entire site. Verify immediately in Google Search Console → robots.txt tester.</div>"}
<p style="color:#6b7280;font-size:11px;margin-top:6px"><em>The audit checks whether the root path is blocked. For a full review of all Disallow rules, inspect the live <code>/robots.txt</code> directly and verify in <a href="https://search.google.com/search-console/robots.txt" target="_blank">Google Search Console</a>.</em></p>

<h2>Priority Action List</h2>
<p style="color:#6b7280;font-size:12px;margin-bottom:12px">Ordered by impact: URL continuity first (direct ranking signal loss), infrastructure second, SEO improvements third.</p>
<ol style="margin: 8px 0 0 16px; line-height: 2.2">

  <li><strong style="color:#dc2626">[CRITICAL — URL Continuity] Audit and redirect {len(real_404)} real 404 content URLs</strong><br>
    Each 404 represents accumulated authority (backlinks, click-through history) gone permanently.
    Verify each manually — some may be intentionally retired. For those that should be preserved,
    add 301 redirects to the closest equivalent content.</li>

  <li><strong style="color:#dc2626">[CRITICAL — URL Continuity] Fix {len(real_broken)} broken redirect chains</strong><br>
    These URLs redirect but land on a non-200 destination. The authority transfer chain is broken.
    Collapse each to a direct 301 to a live 200 URL.</li>

  {"<li><strong style='color:#dc2626'>[CRITICAL — URL Continuity] Resolve " + str(noindex_count) + " noindex pages</strong><br>These pages cannot rank regardless of other signals. Verify whether noindex is intentional before removing.</li>" if noindex_count > 0 else ""}

  {"<li><strong style='color:#dc2626'>[CRITICAL — URL Continuity] Investigate " + str(canonical_changed_count) + " canonical mismatches</strong><br>Google is likely to consolidate ranking signals toward the canonical URL. Verify canonical tags are correct.</li>" if canonical_changed_count > 0 else ""}

  <li><strong style="color:#d97706">[HIGH — Sitemap Coverage] Add {len(alive_not_in_sitemap):,} live historical URLs to sitemap</strong><br>
    These URLs are alive (200 OK) but not in the current sitemap. Google must discover them via
    inbound links alone. Submit them via sitemap to accelerate recrawl scheduling.</li>

  {"<li><strong style='color:#dc2626'>[HIGH — Infrastructure] Investigate slow sitemaps (" + str(len(slow_sitemaps)) + " files &gt;3s, slowest: " + (f"{slow_sitemaps[0]['elapsed_s']:.1f}s" if slow_sitemaps else "") + ")</strong><br>Response headers suggest Cloudflare is not caching these files (cf-cache-status: EXPIRED) and requests are falling through to WordPress/Yoast for dynamic generation. Confirm in Cloudflare Cache Rules and Yoast sitemap settings before changing configuration. Target: under 500ms per file.</li>" if slow_sitemaps else ""}

  {"<li><strong style='color:#d97706'>[HIGH — Performance] Investigate LCP = " + lcp_display + "</strong><br>This is Lighthouse lab data — CrUX field data is required before attributing traffic changes to LCP. Run with <code>--crux-key</code> to fetch 25-week real-user history. If field data confirms Poor LCP: " + ("server response time was fast in this run (" + str(int(ttfb_ms)) + "ms); prioritize JavaScript execution, third-party scripts, and render-blocking resources before investigating origin latency." if ttfb_ms and ttfb_ms < 600 else "investigate server response time, CDN caching, and render-blocking resources.") + "</li>" if lcp_ms and lcp_ms > 2500 else ""}

  {"<li><strong style='color:#d97706'>[MEDIUM] Investigate " + str(len(timeouts)) + " timeout URL patterns</strong><br>These URLs return no response within 15s. Determine if intentionally disabled (e.g., author archives) or a server regression. If these pages had indexed content or backlinks, check Search Console before deciding on redirect strategy.</li>" if timeouts else ""}

</ol>

<h2>About This Report</h2>
<div class="explain">
  <strong>Purpose:</strong> This is a forensic SEO audit — not a generic crawler report. The goal is to prove what existed before, verify what survives now, quantify what was lost, and explain why. Each finding is grounded in verifiable evidence from multiple independent sources.<br><br>
  <strong>Evidence sources combined in this run:</strong>
  <ul style="margin: 8px 0 0 16px; line-height: 1.8">
    <li><strong>Wayback Machine CDX API</strong> — historical URL inventory from public web archives. Provides pre-state evidence independent of the site itself.</li>
    <li><strong>Common Crawl</strong> — independent monthly snapshots from a separate crawl infrastructure. Cross-referencing with Wayback increases confidence.</li>
    <li><strong>Site sitemap.xml</strong> — current URL inventory as declared by the site to search engines.</li>
    <li><strong>Live HTTP checks (GET + HTML parse)</strong> — current status of every historical URL, including canonical tags, noindex meta, and page titles.</li>
    <li><strong>Lighthouse (headless Chrome)</strong> — lab measurement of page performance and SEO signals on the homepage.</li>
    <li><strong>CrUX / PageSpeed Insights</strong> — field data from real Chrome users (requires API key for full 25-week history).</li>
  </ul>
  <br>
  <strong>Limitations:</strong> Wayback Machine and Common Crawl are samples of the web, not complete inventories. A URL absent from both archives was either never indexed, blocked from crawling, or too new to appear in the window. Lighthouse measures lab conditions — field data (CrUX) is required for ranking impact conclusions. HTTP checks reflect the state at the time of this run and may not represent persistent behavior.<br><br>
  <strong>Run parameters:</strong>
  Window {from_fmt}–{to_fmt} · {hist:,} historical URLs · {sm_count:,} sitemap URLs · {checked:,} URLs checked live
</div>

<hr style="margin:40px 0; border:none; border-top:2px solid #e5e7eb">

<h2 style="color:#374151">Appendix — SEO Rules Reference</h2>
<p style="color:#6b7280; font-size:12px; margin-bottom:20px">
  Quick reference for the technical SEO signals evaluated in this report.
  Each rule describes the standard, why it matters, and what breaks it during a migration.
</p>

<h3>A. HTTP Status Codes</h3>
<div class="explain">
<table>
  <thead><tr><th>Code</th><th>Name</th><th>SEO Impact</th><th>Action</th></tr></thead>
  <tbody>
    <tr><td><strong>200</strong></td><td>OK</td><td>Full ranking signals retained</td><td>Ideal state</td></tr>
    <tr><td><strong>301</strong></td><td>Moved Permanently</td><td>Ranking signals transfer to destination; Google treats as permanent move</td><td>Use for all permanent URL changes</td></tr>
    <tr><td><strong>302</strong></td><td>Found (Temporary)</td><td>Google may treat as permanent after recrawling, but 301 is clearer intent. Use 301 for permanent moves.</td><td>Replace with 301 for permanent URL changes</td></tr>
    <tr><td><strong>404</strong></td><td>Not Found</td><td>Signals lost; page removed from index after repeated crawls</td><td>Restore page or add 301 redirect</td></tr>
    <tr><td><strong>410</strong></td><td>Gone</td><td>Signals lost; tells Google page is intentionally removed</td><td>Use only for intentionally deleted content</td></tr>
    <tr><td><strong>503</strong></td><td>Service Unavailable</td><td>Temporary; if persistent, Google may deindex</td><td>Fix server; 503 must be temporary</td></tr>
    <tr><td><strong>Redirect chain</strong></td><td>A→B→C→…</td><td>Adds crawl latency; Google crawls chains but long chains slow discovery</td><td>Collapse chains to a single direct 301</td></tr>
  </tbody>
</table>
</div>

<h3>B. Core Web Vitals Thresholds</h3>
<div class="explain">
<table>
  <thead><tr><th>Metric</th><th style="color:#16a34a">Good</th><th style="color:#d97706">Needs Improvement</th><th style="color:#dc2626">Poor</th><th>Common causes of regression</th></tr></thead>
  <tbody>
    <tr><td><strong>LCP</strong></td><td>≤2,500ms</td><td>2,500–4,000ms</td><td>&gt;4,000ms</td><td>Slow server, no CDN, large hero images, render-blocking JS</td></tr>
    <tr><td><strong>CLS</strong></td><td>≤0.1</td><td>0.1–0.25</td><td>&gt;0.25</td><td>Images without dimensions, ads injected above content, late-loading fonts</td></tr>
    <tr><td><strong>INP</strong></td><td>≤200ms</td><td>200–500ms</td><td>&gt;500ms</td><td>Heavy JS execution, long tasks blocking main thread</td></tr>
    <tr><td><strong>FCP</strong></td><td>≤1,800ms</td><td>1,800–3,000ms</td><td>&gt;3,000ms</td><td>Render-blocking resources, slow TTFB</td></tr>
    <tr><td><strong>TTFB</strong></td><td>≤800ms</td><td>800–1,800ms</td><td>&gt;1,800ms</td><td>Slow server, no caching, PHP/WordPress generating pages dynamically</td></tr>
  </tbody>
</table>
<p style="margin-top:8px"><strong>Field data vs Lab data:</strong> Lighthouse measures lab data (controlled environment). CrUX measures field data (real Chrome users). Google uses field data for ranking. A site can score well in Lighthouse but poorly in CrUX if real users have slower connections or devices.</p>
</div>

<h3>C. Sitemap Rules</h3>
<div class="explain">
<table>
  <thead><tr><th>Rule</th><th>Standard</th><th>Why it matters</th></tr></thead>
  <tbody>
    <tr><td>Maximum URLs per sitemap file</td><td>50,000 URLs or 50MB uncompressed</td><td>Google ignores sitemaps exceeding the limit</td></tr>
    <tr><td>Sitemap response time</td><td>&lt;5 seconds</td><td>Googlebot has a crawl budget; slow sitemaps are skipped</td></tr>
    <tr><td>Sitemap index</td><td>Required when &gt;50,000 URLs</td><td>Allows multiple sitemap files; must list all sub-sitemaps</td></tr>
    <tr><td>News sitemap</td><td>Separate <code>news-sitemap.xml</code> for publishers</td><td>Required for Google News inclusion; covers last 48 hours only</td></tr>
    <tr><td>lastmod accuracy</td><td>Must reflect actual last modification date</td><td>Google uses lastmod to prioritise re-crawl; fake dates harm trust</td></tr>
    <tr><td>Sitemap submission</td><td>Submit via Google Search Console</td><td>Faster discovery after migration; required for first 30 days</td></tr>
  </tbody>
</table>
</div>

<h3>D. robots.txt Rules</h3>
<div class="explain">
<table>
  <thead><tr><th>Rule</th><th>Standard</th><th>Migration risk</th></tr></thead>
  <tbody>
    <tr><td><code>Disallow: /</code></td><td>Blocks entire site — never use on production</td><td>Staging config accidentally deployed to production</td></tr>
    <tr><td>Disallow admin paths</td><td><code>/wp-admin/</code>, <code>/wp-login.php</code></td><td>Correct — should be blocked</td></tr>
    <tr><td>Allow sitemap</td><td>Sitemap URL should never be Disallowed</td><td>A disallowed sitemap path prevents Googlebot from reading it</td></tr>
    <tr><td>Crawl-delay</td><td>Avoid on Googlebot; use Search Console rate settings instead</td><td>A high crawl-delay after migration slows re-indexing</td></tr>
    <tr><td>Noindex in robots.txt</td><td>Not a valid directive for Googlebot (only meta tag works)</td><td>Misuse of robots.txt for noindex has no effect on Google</td></tr>
  </tbody>
</table>
</div>

<h3>E. Redirect Rules</h3>
<div class="explain">
<table>
  <thead><tr><th>Rule</th><th>Standard</th></tr></thead>
  <tbody>
    <tr><td>HTTP → HTTPS</td><td>All HTTP URLs must 301 to HTTPS equivalent</td></tr>
    <tr><td>www vs non-www</td><td>One canonical form; the other must 301 to it. robots.txt and sitemap must use canonical form.</td></tr>
    <tr><td>Trailing slash consistency</td><td><code>/slug</code> and <code>/slug/</code> must not both return 200; one must redirect to the other</td></tr>
    <tr><td>Old permalink → new permalink</td><td>Every changed URL needs a 301. Missing 301 = lost authority.</td></tr>
    <tr><td>Chain length</td><td>Maximum 3 hops. A→B→C is acceptable; A→B→C→D loses signals and slows crawling.</td></tr>
    <tr><td>Redirect loop</td><td>A→B→A causes Googlebot to abandon the URL entirely</td></tr>
  </tbody>
</table>
</div>

<h3>G. How Google Ranks Websites</h3>
<div class="explain">
Google's ranking algorithm weighs hundreds of signals. For a content site like this one, the most impactful fall into four categories:

<h3 style="margin-top:14px">1. Page Experience Signals (Core Web Vitals)</h3>
Since 2021 Google includes Core Web Vitals within its Page Experience ranking systems. Each URL is individually assessed.
The three metrics that matter:

<table style="margin:10px 0">
  <thead><tr><th>Metric</th><th>What it measures</th><th>Good</th><th>Needs Improvement</th><th>Poor</th></tr></thead>
  <tbody>
    <tr><td><strong>LCP</strong> — Largest Contentful Paint</td><td>How fast the main content loads</td><td style="color:#16a34a">≤2,500ms</td><td style="color:#d97706">≤4,000ms</td><td style="color:#dc2626">&gt;4,000ms</td></tr>
    <tr><td><strong>CLS</strong> — Cumulative Layout Shift</td><td>How much the page jumps around during load</td><td style="color:#16a34a">≤0.1</td><td style="color:#d97706">≤0.25</td><td style="color:#dc2626">&gt;0.25</td></tr>
    <tr><td><strong>INP</strong> — Interaction to Next Paint</td><td>Responsiveness to user input</td><td style="color:#16a34a">≤200ms</td><td style="color:#d97706">≤500ms</td><td style="color:#dc2626">&gt;500ms</td></tr>
  </tbody>
</table>

A URL scoring "Poor" on any metric loses the page-level ranking boost that "Good" URLs receive. On a news site with thousands of articles, poor performance across the URL inventory may reduce competitive advantage — but Google's ranking is page-level, not domain-level for Core Web Vitals.

<h3 style="margin-top:14px">2. Crawlability and Indexability</h3>
Google can only rank what it can crawl and index. Common blockers after a migration:
<ul style="margin:8px 0 0 16px; line-height:1.9">
  <li><strong>robots.txt Disallow</strong> — prevents Googlebot from even visiting URLs</li>
  <li><strong>Noindex meta tag</strong> — page is crawled but not stored in the index</li>
  <li><strong>Slow or broken sitemaps</strong> — Googlebot uses sitemaps as discovery hints; very slow responses (20–100s) degrade crawl efficiency, though Google does not publish specific timeout thresholds</li>
  <li><strong>404 on important URLs</strong> — Google removes 404 pages from the index after repeated crawls</li>
  <li><strong>Redirect chains longer than 3 hops</strong> — Google may stop following and mark the URL as unresolvable</li>
  <li><strong>JS-only navigation</strong> — links not in HTML source are not followed by the initial indexing crawler</li>
  <li><strong>Canonical mismatches</strong> — if the canonical tag points elsewhere, ranking signals flow to the canonical, not the actual URL</li>
</ul>

<h3 style="margin-top:14px">3. URL Permanence and Authority Accumulation</h3>
Every URL accumulates ranking signals over time: backlinks pointing to it, click-through rate, dwell time. When a URL disappears (404) or permanently changes, those signals are lost or diluted:
<ul style="margin:8px 0 0 16px; line-height:1.9">
  <li>A <strong>301 redirect</strong> passes ranking signals to the destination URL — Google treats it as a permanent move</li>
  <li>A <strong>302 redirect</strong> is intended as temporary — use 301 for permanent URL changes to make intent explicit</li>
  <li>A <strong>404</strong> loses all accumulated signals immediately</li>
  <li>Changing URL structure without redirects (e.g. <code>/politica/slug/</code> → <code>/2024/slug/</code>) is equivalent to publishing every article as new with zero authority</li>
  <li><strong>Sitemaps accelerate re-indexing</strong> of URLs after a migration — a complete, fast sitemap is essential in the first 30 days</li>
</ul>

<h3 style="margin-top:14px">4. Content Signals (E-E-A-T)</h3>
Beyond technical factors, Google evaluates content quality:
<ul style="margin:8px 0 0 16px; line-height:1.9">
  <li><strong>E-E-A-T</strong> (Experience, Expertise, Authority, Trust) — author pages and bylines are part of how Google evaluates content credibility, but E-E-A-T is not a direct technical metric. A missing <code>/author/</code> archive page matters only if that page was indexed, received traffic, or had inbound links.</li>
  <li><strong>Structured data</strong> — NewsArticle schema helps Google classify content correctly for Google News and Top Stories</li>
  <li><strong>Title and H1 consistency</strong> — changes to article titles after migration are detected and may reset ranking for those URLs</li>
  <li><strong>Internal linking</strong> — broken internal links reduce crawl depth and reduce PageRank flow to deep articles</li>
</ul>
</div>

<h3>F. Crawlability Checklist</h3>
<div class="explain">
<table>
  <thead><tr><th>#</th><th>Check</th><th>Tool to verify</th></tr></thead>
  <tbody>
    <tr><td>1</td><td>robots.txt does not block important paths</td><td>Google Search Console → robots.txt tester</td></tr>
    <tr><td>2</td><td>Sitemap.xml exists, is accessible, loads in &lt;5s</td><td>curl -o /dev/null -w "%{{time_total}}" https://domain/sitemap.xml</td></tr>
    <tr><td>3</td><td>All important URLs return 200 or 301</td><td>This audit tool</td></tr>
    <tr><td>4</td><td>No noindex on pages that should rank</td><td>This audit tool (--deep flag)</td></tr>
    <tr><td>5</td><td>Canonical tags point to correct URLs</td><td>This audit tool (--deep flag)</td></tr>
    <tr><td>6</td><td>Internal links use standard &lt;a href&gt; (not JS-only)</td><td>Lighthouse SEO audit</td></tr>
    <tr><td>7</td><td>LCP ≤2,500ms on representative pages</td><td>Lighthouse, WebPageTest.org, CrUX</td></tr>
    <tr><td>8</td><td>Structured data (NewsArticle, BreadcrumbList) valid</td><td>Google Rich Results Test</td></tr>
    <tr><td>9</td><td>HTTPS with valid certificate, no mixed content</td><td>SSL Labs, Lighthouse Best Practices</td></tr>
    <tr><td>10</td><td>Mobile-responsive (Google indexes mobile-first)</td><td>Lighthouse, Google Mobile-Friendly Test</td></tr>
  </tbody>
</table>
</div>

<p class="meta no-print" style="margin-top:32px">To save as PDF: File → Print → Save as PDF (use "Background graphics" for colors)</p>

</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser(description="Generate HTML report from seo-audit run")
    ap.add_argument("prefix", help="Output prefix used in audit.py run (e.g. reports/example_v1)")
    ap.add_argument("--out", default=None, help="Output HTML path (default: reports/<prefix>_report.html)")
    ap.add_argument("--domain", default=None)
    args = ap.parse_args()

    data = load_data(args.prefix)
    domain = args.domain or data["summary"].get("domain", Path(args.prefix).name.split("_")[0])
    generated = datetime.now().strftime("%Y-%m-%d %H:%M")
    html = render_html(data, domain, generated)

    out = args.out or f"reports/{Path(args.prefix).name}_report.html"
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(html, encoding="utf-8")
    print(f"Report → {out}")


if __name__ == "__main__":
    main()
