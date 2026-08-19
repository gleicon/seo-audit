#!/usr/bin/env python3
"""
SEO Migration Audit
Collects historical URLs from Wayback + Common Crawl, checks live status,
compares against current sitemap, fetches CrUX Core Web Vitals history,
produces actionable diff report.
"""

import asyncio
import aiohttp
import argparse
import csv
import json
import gzip
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
import defusedxml.ElementTree as ET  # stdlib ET vulnerable to XXE / billion-laughs

# ── Common Crawl indices (newest first) ─────────────────────────────────────
# Covers 2025 migration window + 2026 for current-state comparison.
# CC week numbers map roughly: -04=Jan, -08=Feb, -12=Mar, -17=Apr, -21=May, -25=Jun, -30=Jul
CC_INDICES = [
    "CC-MAIN-2026-25",  # Jun 2026
    "CC-MAIN-2026-21",  # May 2026
    "CC-MAIN-2026-17",  # Apr 2026
    "CC-MAIN-2026-12",  # Mar 2026
    "CC-MAIN-2025-26",  # Jun 2025
    "CC-MAIN-2025-21",  # May 2025
    "CC-MAIN-2025-18",  # Apr 2025
    "CC-MAIN-2025-13",  # Mar 2025
    "CC-MAIN-2025-08",  # Feb 2025
    "CC-MAIN-2025-05",  # Jan 2025
]

WAYBACK_CDX = "https://web.archive.org/cdx/search/cdx"
CC_INDEX_BASE = "https://index.commoncrawl.org"
CC_CDX_BASE = "https://data.commoncrawl.org/cc-index/collections"
CRUX_HISTORY_URL = "https://chromeuxreport.googleapis.com/v1/records:queryHistoryRecord"
PSI_URL = "https://www.googleapis.com/pagespeedonline/v5/runPagespeed"
UA = "SEO-Audit-Bot/1.0 (migration audit; contact @gmail.com)"


# ── Data collection ──────────────────────────────────────────────────────────

async def fetch_wayback_urls(session: aiohttp.ClientSession, domain: str,
                              from_date: str, to_date: str,
                              max_pages: int = 100) -> set:
    """
    Fetch URLs via CDX resumeKey pagination.
    Uses matchType=domain + collapse=urlkey + text output — fastest combo that
    works with date filters (JSON bulk queries with /* wildcard 504 on CDX).
    max_pages × PAGE_SIZE ≈ max_pages × 500 unique collapsed URLs.
    """
    PAGE_SIZE = 500
    urls: set = set()
    url_first_seen: dict = {}  # url → YYYYMM of first CDX snapshot in window
    resume_key: str | None = None
    page_num = 0

    print(f"  [wayback] fetching CDX pages (max={max_pages}, {PAGE_SIZE}/page, collapse=urlkey) ...")

    while page_num < max_pages:
        params: dict = {
            "url": domain,
            "matchType": "domain",
            "output": "text",
            "fl": "original,statuscode,timestamp",
            "collapse": "urlkey",
            "from": from_date,
            "to": to_date,
            "limit": PAGE_SIZE,
            "showResumeKey": "true",
        }
        if resume_key:
            params["resumeKey"] = resume_key

        text = None
        for attempt in range(3):
            try:
                async with session.get(
                    WAYBACK_CDX, params=params,
                    timeout=aiohttp.ClientTimeout(total=60),
                    headers={"User-Agent": UA},
                ) as resp:
                    if resp.status == 429:
                        wait = 30 * (attempt + 1)
                        print(f"  [wayback] 429 rate-limit, waiting {wait}s ...")
                        await asyncio.sleep(wait)
                        continue
                    if resp.status != 200:
                        print(f"  [wayback] HTTP {resp.status} on page {page_num}")
                        text = None
                        break
                    text = await resp.text()
                    break
            except Exception as exc:
                print(f"  [wayback] error on page {page_num} attempt {attempt+1}: {exc}")
                await asyncio.sleep(5)
        if text is None:
            break

        lines = text.strip().splitlines()
        if not lines:
            break

        # Last line may be resume key (opaque base64-ish string, not a URL)
        last = lines[-1]
        if "\t" not in last and not last.startswith("http"):
            resume_key = last
            data_lines = lines[:-1]
        else:
            resume_key = None
            data_lines = lines

        added = 0
        for line in data_lines:
            parts = line.split(" ")  # text output: url status [timestamp]
            if len(parts) < 2:
                continue
            url = parts[0]
            status = parts[1].strip()
            timestamp = parts[2].strip() if len(parts) > 2 else ""
            if url.startswith("http") and status in ("200", "301", "302", "-"):
                urls.add(url)
                added += 1
                if timestamp and len(timestamp) >= 6 and url not in url_first_seen:
                    url_first_seen[url] = timestamp[:6]  # YYYYMM

        page_num += 1
        print(f"  [wayback] page {page_num}: +{added} → {len(urls):,} unique URLs")

        if not resume_key:
            print(f"  [wayback] complete")
            break

    print(f"  [wayback] {len(urls):,} URLs total ({page_num} pages)")
    return urls, url_first_seen


def _domain_to_surt(domain: str) -> str:
    """'example.com.br' → 'br,com,example' (matches all subdomains)."""
    parts = domain.lower().rstrip('.').split('.')
    parts.reverse()
    return ','.join(parts)


async def fetch_commoncrawl_urls(session: aiohttp.ClientSession, domain: str,
                                  indices: list) -> tuple[set, dict, bool]:
    """
    Fetch CC URLs via direct CDX shard block access (no rate limits).
    Uses cluster.idx to locate exactly which shard blocks contain our domain,
    then fetches only those blocks via HTTP Range requests.
    Returns (urls, url_first_seen, cc_available).
    """
    surt_prefix = _domain_to_surt(domain)
    urls: set = set()
    url_first_seen_cc: dict = {}
    any_success = False

    for crawl in indices:
        print(f"  [cc] {crawl} (cluster.idx scan) ...")
        idx_url = f"{CC_CDX_BASE}/{crawl}/indexes/cluster.idx"

        # 1. Stream cluster.idx, stop once we've passed our SURT range
        blocks: list = []  # (shard, offset, length)
        past_our_range = False
        try:
            async with session.get(
                idx_url,
                timeout=aiohttp.ClientTimeout(total=120),
                headers={"User-Agent": UA},
            ) as resp:
                if resp.status == 404:
                    print(f"  [cc] {crawl} cluster.idx not found (crawl may not exist)")
                    continue
                if resp.status != 200:
                    print(f"  [cc] {crawl} cluster.idx HTTP {resp.status}")
                    continue

                buf = b""
                async for chunk in resp.content.iter_chunked(65536):
                    buf += chunk
                    while b"\n" in buf:
                        line_bytes, buf = buf.split(b"\n", 1)
                        line = line_bytes.decode("utf-8", errors="replace").rstrip()
                        if not line:
                            continue
                        parts = line.split("\t")
                        if len(parts) < 5:
                            continue
                        key = parts[0].split(" ")[0]
                        shard = parts[1]
                        try:
                            offset = int(parts[2])
                            length = int(parts[3])
                        except (ValueError, IndexError):
                            continue

                        if key.startswith(surt_prefix):
                            blocks.append((shard, offset, length))
                        elif blocks and key > surt_prefix:
                            past_our_range = True
                            break

                    if past_our_range:
                        break

        except Exception as exc:
            print(f"  [cc] {crawl} cluster.idx error: {exc}")
            continue

        if not blocks:
            print(f"  [cc] {crawl}: no blocks for {surt_prefix}")
            any_success = True
            continue

        # 2. Download each relevant block via HTTP Range request
        crawl_count = 0
        for shard, offset, length in blocks:
            block_url = f"{CC_CDX_BASE}/{crawl}/indexes/{shard}"
            headers = {
                "Range": f"bytes={offset}-{offset + length - 1}",
                "User-Agent": UA,
            }
            try:
                async with session.get(
                    block_url,
                    headers=headers,
                    timeout=aiohttp.ClientTimeout(total=60),
                ) as resp:
                    if resp.status not in (200, 206):
                        print(f"  [cc] {crawl}/{shard}@{offset} HTTP {resp.status}")
                        continue
                    raw = await resp.read()

                decompressed = gzip.decompress(raw).decode("utf-8", errors="replace")
                for line in decompressed.splitlines():
                    if surt_prefix not in line:
                        continue
                    try:
                        json_start = line.index("{")
                        record = json.loads(line[json_start:])
                        u = record.get("url")
                        if not u:
                            continue
                        urls.add(u)
                        crawl_count += 1
                        ts = line.split(" ")[1] if " " in line else ""
                        yyyymm = ts[:6] if len(ts) >= 6 else ""
                        if yyyymm and (u not in url_first_seen_cc or yyyymm < url_first_seen_cc[u]):
                            url_first_seen_cc[u] = yyyymm
                    except (ValueError, json.JSONDecodeError):
                        pass

            except Exception as exc:
                print(f"  [cc] {crawl}/{shard}@{offset} error: {exc}")

        print(f"  [cc] {crawl}: {crawl_count:,} URLs from {len(blocks)} block(s)")
        any_success = True

    if not any_success:
        print("  [cc] No crawls succeeded — check network connectivity")
    return urls, url_first_seen_cc, any_success


async def fetch_sitemap_urls(session: aiohttp.ClientSession, domain: str,
                             max_sitemaps: int = 200) -> set:
    candidates = [
        f"https://www.{domain}/sitemap.xml",
        f"https://{domain}/sitemap.xml",
        f"https://www.{domain}/sitemap_index.xml",
        f"https://{domain}/sitemap_index.xml",
        f"https://www.{domain}/news-sitemap.xml",
        f"https://www.{domain}/sitemap-news.xml",
        f"https://www.{domain}/post-sitemap.xml",
        f"https://www.{domain}/page-sitemap.xml",
    ]
    visited: set = set()
    urls: set = set()
    sem = asyncio.Semaphore(10)  # concurrent sub-sitemap fetches
    slow_sitemaps: list = []

    async def fetch_one(url: str) -> tuple[list, list, float]:
        """Returns (sub_sitemaps, page_urls, elapsed_seconds)."""
        t0 = asyncio.get_event_loop().time()
        sub: list = []
        page: list = []
        async with sem:
            try:
                async with session.get(
                    url, timeout=aiohttp.ClientTimeout(total=20),
                    headers={"User-Agent": UA}, allow_redirects=True
                ) as resp:
                    elapsed = asyncio.get_event_loop().time() - t0
                    if resp.status != 200:
                        return sub, page, elapsed
                    raw = await resp.content.read(10 * 1024 * 1024)  # 10MB max per sitemap
                    if url.endswith(".gz"):
                        raw = gzip.decompress(raw)
                    root = ET.fromstring(raw)
                    ns = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}
                    for child in root.findall(".//sm:sitemap/sm:loc", ns):
                        sub.append(child.text.strip())
                    for loc in root.findall(".//sm:url/sm:loc", ns):
                        page.append(loc.text.strip())
                    elapsed = asyncio.get_event_loop().time() - t0
            except Exception:
                elapsed = asyncio.get_event_loop().time() - t0
        return sub, page, elapsed

    # Breadth-first sitemap traversal with concurrency
    queue: list = list(candidates)
    sitemaps_fetched = 0

    while queue and (max_sitemaps == 0 or sitemaps_fetched < max_sitemaps):
        batch = []
        for url in queue:
            if url not in visited and (max_sitemaps == 0 or sitemaps_fetched + len(batch) < max_sitemaps):
                visited.add(url)
                batch.append(url)
        queue = []

        if not batch:
            break

        tasks = [fetch_one(url) for url in batch]
        results = await asyncio.gather(*tasks)
        sitemaps_fetched += len(batch)

        for url, (sub, page, elapsed) in zip(batch, results):
            urls.update(page)
            queue.extend(sub)
            if elapsed > 3.0:
                slow_sitemaps.append({"url": url, "elapsed_s": round(elapsed, 2), "url_count": len(page)})

        print(f"  [sitemap] fetched {sitemaps_fetched} sitemaps → {len(urls):,} URLs so far")

    if slow_sitemaps:
        print(f"\n  Slow sitemaps (>3s):")
        for s in sorted(slow_sitemaps, key=lambda x: -x["elapsed_s"])[:10]:
            print(f"    {s['elapsed_s']:>6.2f}s  {s['url']}")

    if max_sitemaps > 0 and sitemaps_fetched >= max_sitemaps:
        print(f"  [sitemap] hit max_sitemaps={max_sitemaps} limit — use --max-sitemaps 0 for unlimited")

    print(f"  [sitemap] {len(urls):,} URLs total from {sitemaps_fetched} sitemaps")
    return urls, slow_sitemaps


async def fetch_robots(session: aiohttp.ClientSession, domain: str) -> str:
    for scheme in ("https", "http"):
        try:
            async with session.get(
                f"{scheme}://{domain}/robots.txt",
                timeout=aiohttp.ClientTimeout(total=10),
                headers={"User-Agent": UA}
            ) as resp:
                if resp.status == 200:
                    return await resp.text()
        except Exception:
            pass
    return ""


# ── Live URL checking ────────────────────────────────────────────────────────

async def check_url(session: aiohttp.ClientSession, url: str,
                    sem: asyncio.Semaphore, deep: bool = False) -> dict:
    result = {
        "url": url,
        "status": None,
        "final_status": None,
        "final_url": None,
        "canonical": None,
        "title": None,
        "noindex": False,
    }
    async with sem:
        method = "GET" if deep else "HEAD"
        try:
            async with session.request(
                method, url,
                allow_redirects=True,
                timeout=aiohttp.ClientTimeout(total=15),
                headers={"User-Agent": UA}
            ) as resp:
                final = str(resp.url)
                init_status = resp.history[0].status if resp.history else resp.status
                result["status"] = init_status
                result["final_status"] = resp.status
                result["final_url"] = final if final != url else None

                if deep and resp.status == 200:
                    try:
                        html = await resp.text(errors="replace")
                        # Canonical
                        import re
                        m = re.search(r'<link[^>]+rel=["\']canonical["\'][^>]+href=["\'](.*?)["\']',
                                      html, re.I)
                        if m:
                            result["canonical"] = m.group(1)
                        # Title
                        m2 = re.search(r"<title[^>]*>(.*?)</title>", html, re.I | re.S)
                        if m2:
                            result["title"] = m2.group(1).strip()[:200]
                        # Noindex
                        result["noindex"] = bool(re.search(
                            r'<meta[^>]+name=["\']robots["\'][^>]+content=["\'][^"\']*noindex',
                            html, re.I))
                    except Exception:
                        pass
        except asyncio.TimeoutError:
            result["status"] = "timeout"
        except Exception:
            result["status"] = "error"
    return result


async def fetch_crux_history(session: aiohttp.ClientSession, url: str,
                             api_key: str | None = None) -> dict:
    """
    Fetch 25-week CrUX history for a URL.
    With api_key: uses CrUX History API directly.
    Without api_key: uses PageSpeed Insights (returns latest snapshot only).
    Returns dict with metric timeseries or empty dict on failure.
    """
    if api_key:
        payload = {
            "url": url,
            "metrics": ["largest_contentful_paint", "cumulative_layout_shift",
                        "interaction_to_next_paint", "first_contentful_paint"],
            "formFactor": "ALL_FORM_FACTORS",
        }
        try:
            async with session.post(
                CRUX_HISTORY_URL,
                json=payload,
                headers={"X-Goog-Api-Key": api_key},  # key in header, not URL query param
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                body = await resp.text()
                print(f"  [crux] HTTP {resp.status}: {body[:200]}")
        except Exception as exc:
            print(f"  [crux] error: {exc}")
        return {}
    else:
        # PageSpeed Insights: no API key required, returns latest CrUX snapshot
        params = {"url": url, "strategy": "mobile", "category": "performance"}
        try:
            async with session.get(
                PSI_URL, params=params,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    return {}
                data = await resp.json()
                # Extract CrUX field data
                field = data.get("loadingExperience", {})
                origin_field = data.get("originLoadingExperience", {})
                return {
                    "url": url,
                    "source": "psi_field_data",
                    "url_metrics": field.get("metrics", {}),
                    "origin_metrics": origin_field.get("metrics", {}),
                    "overall_category": field.get("overall_category", "N/A"),
                    "timestamp": datetime.now().isoformat(),
                }
        except Exception as exc:
            print(f"  [crux/psi] error: {exc}")
        return {}


async def fetch_crux_origin(session: aiohttp.ClientSession, domain: str,
                             api_key: str | None = None) -> dict:
    """Fetch CrUX history for entire origin (domain-level, not per-URL)."""
    origin = f"https://{domain}"
    if api_key:
        payload = {
            "origin": origin,
            "metrics": ["largest_contentful_paint", "cumulative_layout_shift",
                        "interaction_to_next_paint", "first_contentful_paint"],
        }
        try:
            async with session.post(
                CRUX_HISTORY_URL,
                json=payload,
                headers={"X-Goog-Api-Key": api_key},
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                body = await resp.text()
                print(f"  [crux-origin] HTTP {resp.status}: {body[:200]}")
        except Exception as exc:
            print(f"  [crux-origin] error: {exc}")
        return {}
    else:
        params = {"url": origin, "strategy": "mobile", "category": "performance"}
        try:
            async with session.get(
                PSI_URL, params=params,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as resp:
                if resp.status != 200:
                    return {}
                data = await resp.json()
                return {
                    "origin": origin,
                    "source": "psi_origin_field_data",
                    "metrics": data.get("originLoadingExperience", {}).get("metrics", {}),
                    "overall_category": data.get("originLoadingExperience", {}).get("overall_category", "N/A"),
                    "timestamp": datetime.now().isoformat(),
                }
        except Exception as exc:
            print(f"  [crux/psi-origin] error: {exc}")
        return {}


def format_crux_metric(metric_data: dict, metric_key: str) -> str:
    """Format a CrUX metric for display."""
    m = metric_data.get(metric_key, {})
    if not m:
        return "no data"
    # CrUX API format: percentiles + histogram
    p75 = m.get("percentiles", {}).get("p75")
    cat = m.get("category", "?")
    if p75 is not None:
        if "layout_shift" in metric_key:
            return f"p75={p75:.3f} ({cat})"
        return f"p75={p75}ms ({cat})"
    # PSI format: distributions + percentile
    perc = m.get("percentile")
    category = m.get("category", "?")
    if perc is not None:
        if "LAYOUT_SHIFT" in metric_key:
            return f"p75={perc/100:.3f} ({category})"
        return f"p75={perc}ms ({category})"
    return "data present"


def categorize(r: dict) -> str:
    s = r["status"]
    fs = r["final_status"]
    if s in ("timeout", "error", None):
        return "error"
    if s == 200:
        return "alive"
    if s in (301, 302, 307, 308):
        return "redirected_ok" if fs == 200 else "broken_redirect"
    if s == 404:
        return "not_found"
    if s == 410:
        return "gone"
    if s == 403:
        return "forbidden"
    return f"other_{s}"


# ── Report ───────────────────────────────────────────────────────────────────

def run_lighthouse(url: str, out_prefix: str) -> dict:
    """
    Run Lighthouse headless on url. Returns extracted scores or empty dict.
    Requires: npx lighthouse (or lighthouse in PATH).
    """
    lighthouse_bin = shutil.which("lighthouse") or "npx"
    cmd_base = [lighthouse_bin] if lighthouse_bin != "npx" else ["npx", "lighthouse"]

    report_path = f"{out_prefix}_lighthouse.json"
    cmd = cmd_base + [
        url,
        "--output=json",
        f"--output-path={report_path}",
        "--chrome-flags=--headless --no-sandbox --disable-gpu",
        "--only-categories=performance,seo,best-practices,accessibility",
        "--quiet",
        "--no-enable-error-reporting",
    ]

    print(f"  [lighthouse] running on {url} (this takes ~30–60s) ...")
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            print(f"  [lighthouse] failed: {proc.stderr[:300]}")
            return {}
    except subprocess.TimeoutExpired:
        print("  [lighthouse] timed out after 120s")
        return {}
    except FileNotFoundError:
        print("  [lighthouse] not found — install with: npm install -g lighthouse")
        return {}

    try:
        with open(report_path) as f:
            raw = json.load(f)
    except Exception as exc:
        print(f"  [lighthouse] could not read report: {exc}")
        return {}

    cats = raw.get("categories", {})
    audits = raw.get("audits", {})

    result = {
        "url": url,
        "scores": {k: round(v.get("score", 0) * 100) for k, v in cats.items()},
        "lcp_ms": audits.get("largest-contentful-paint", {}).get("numericValue"),
        "cls": audits.get("cumulative-layout-shift", {}).get("numericValue"),
        "fcp_ms": audits.get("first-contentful-paint", {}).get("numericValue"),
        "tbt_ms": audits.get("total-blocking-time", {}).get("numericValue"),
        "speed_index": audits.get("speed-index", {}).get("numericValue"),
        "seo_issues": [
            {"id": k, "title": v.get("title"), "description": v.get("description", "")[:200]}
            for k, v in audits.items()
            if v.get("score") is not None and v.get("score") < 1
            and k.startswith(("meta-description", "canonical", "robots-txt", "hreflang",
                              "document-title", "link-text", "crawlable-anchors",
                              "is-crawlable", "structured-data", "tap-targets"))
        ],
        "report_file": report_path,
    }
    print(f"  [lighthouse] performance={result['scores'].get('performance','?')} "
          f"seo={result['scores'].get('seo','?')} "
          f"LCP={int(result['lcp_ms'] or 0)}ms CLS={result['cls']:.3f}")
    return result


def print_crux_section(crux_origin: dict, crux_url: dict | None = None):
    print("\nCore Web Vitals (CrUX field data):")
    if not crux_origin:
        print("  No CrUX data available (site may have insufficient traffic or need API key)")
        return

    source = crux_origin.get("source", "crux")
    metrics = crux_origin.get("metrics", {})
    overall = crux_origin.get("overall_category", "?")
    print(f"  Source  : {source}")
    print(f"  Overall : {overall}")

    metric_map = {
        "LARGEST_CONTENTFUL_PAINT_MS": "LCP",
        "CUMULATIVE_LAYOUT_SHIFT_SCORE": "CLS",
        "INTERACTION_TO_NEXT_PAINT": "INP",
        "FIRST_CONTENTFUL_PAINT_MS": "FCP",
    }
    for key, label in metric_map.items():
        val = format_crux_metric(metrics, key)
        print(f"  {label:<6}: {val}")

    if crux_url:
        url_metrics = crux_url.get("url_metrics") or crux_url.get("metrics", {})
        url_overall = crux_url.get("overall_category", "?")
        print(f"\n  Homepage URL — overall: {url_overall}")
        for key, label in metric_map.items():
            val = format_crux_metric(url_metrics, key)
            print(f"  {label:<6}: {val}")


import re as _re

# Substrings that identify Wayback crawl artifacts, not real content pages
_ARTIFACT_SUBSTRINGS = (
    "/cdn-cgi/",        # Cloudflare challenge/error URLs
    "/_tracker",
    # Tracker/analytics beacon suffixes appended by crawlers
    "current.cmp", "current.id", "current.mdm", "current.src", "current.tct",
    "current.cnt", "current.trm", "current.plt", "current.fmt", "current.typ",
    "current.pgs", "current.cls", "current.hsh",
    "current_add.rf", "current_add.ep", "current_add.fd",
    "udata.vst", "udata.uag",
    "session.pgs", "session.cls", "session.hsh",
    "/;http", "/;https",
    "form-subscribe", "hs-cta",
    "#:~:text=", "%23:~:text=",  # Chrome text fragment (plain + URL-encoded)
    "javascript:", "mailto:", "data:",
    "/_embed", "/robots.txt?",
)

# Regex patterns for artifact detection
_ARTIFACT_RE = _re.compile(
    r'/[*][A-Z0-9]{8,}[*]'
    r'|/[-]?\d{2,3}\.\d{4,}$'
    r'|/[-]?\d+px$'
    r'|/\d{1,2}$'
    r'|/\[|/%5B'
    r'|/\d*https?://'
    r'|/\s'
    r'|[?&]_ga=|[?&]utm_'
    r'|/\.[a-zA-Z]'
    r'|/%20[A-Za-z]'
    r'|/[A-Z]{3,}(?:[/-]|$)'
    r'|/%3E|/%3C|/%22|/%27'       # encoded > < " '
    r'|/%E2%9[0-9A-F]%[0-9A-F]{2}'  # Unicode special chars
    r'|/\.[A-Z]{2,}'              # .ARA .BR as path segment
)

# A path segment that is a bare capitalized word (anchor text leaked from HTML)
# e.g. /Carlson  /Morozov  /Peruzzo  /anunciar
# Rule: last path segment is 3-20 purely alphabetic chars, no hyphen, follows a non-trivial path
_BARE_WORD_RE = _re.compile(r'/[a-zA-Z]{3,20}$')
_SLUG_RE = _re.compile(r'-')  # real slugs almost always contain at least one hyphen

def is_artifact(url: str) -> bool:
    """True if url is a Wayback/CC crawl artifact, not a real canonical content URL."""
    if len(url) > 400:
        return True
    if "%0A" in url or "%0D" in url:
        return True
    if "@" in url.split("?")[0]:
        return True
    for pat in _ARTIFACT_SUBSTRINGS:
        if pat in url:
            return True
    if _ARTIFACT_RE.search(url):
        return True
    # Bare word at end of a multi-segment path with no hyphen = anchor text leak
    path = url.split("?")[0]
    m = _BARE_WORD_RE.search(path)
    if m:
        segment = m.group(0)[1:]  # strip leading /
        # Allow if it's the only segment (e.g. /contato, /sobre) or has a hyphen
        path_parts = [p for p in path.split("/") if p]
        if len(path_parts) >= 3 and not _SLUG_RE.search(segment):
            return True
    return False


def url_content_class(url: str) -> str:
    """Classify a URL into content, asset, wordpress_system, or artifact."""
    if is_artifact(url):
        return "artifact"
    path = url.split("?")[0].lower()
    # Assets
    if _re.search(r'\.(pdf|doc|docx|xls|xlsx|ppt|pptx|zip|jpg|jpeg|png|gif|svg|mp4|mp3|webp)$', path):
        return "asset"
    # WordPress system URLs (not real indexable content)
    if any(x in path for x in ("/wp-admin/", "/wp-login", "/wp-json/", "/wp-content/",
                                "/feed/", "?s=", "?p=", "?page_id=", "?attachment_id=",
                                "/xmlrpc", "/trackback/")):
        return "wordpress_system"
    if _re.search(r'/author/[^/]+/?$', path):
        return "wordpress_author"
    return "content"


def print_report(domain, results, historical, sitemap_urls, robots_txt,
                 crux_origin, crux_url, lh_result, args):
    cats: dict = {}
    for r in results:
        cats.setdefault(categorize(r), []).append(r)

    # Classify 404s: artifact vs. asset (PDF/doc) vs. real content
    not_found_all = cats.get("not_found", [])
    real_not_found = [r for r in not_found_all
                      if url_content_class(r["url"]) == "content"]
    asset_not_found = [r for r in not_found_all
                       if url_content_class(r["url"]) == "asset"]
    artifact_404_count = sum(1 for r in not_found_all if is_artifact(r["url"]))
    real_broken = [r for r in cats.get("broken_redirect", [])
                   if url_content_class(r["url"]) in ("content", "asset")]

    new_urls = sitemap_urls - historical
    dropped = historical - sitemap_urls

    print(f"""
{'=' * 62}
SEO MIGRATION AUDIT — {domain}
Generated : {datetime.now().strftime('%Y-%m-%d %H:%M')}
Window    : {args.from_date} → {args.to_date}
{'=' * 62}

Historical URLs collected : {len(historical):>10,}
Current sitemap URLs      : {len(sitemap_urls):>10,}
URLs checked live         : {len(results):>10,}

Live status:
  Alive (200)             : {len(cats.get('alive', [])):>10,}
  Redirected (3xx→200)    : {len(cats.get('redirected_ok', [])):>10,}
  Broken redirect (real)  : {len(real_broken):>10,}
  Not found 404 (real)    : {len(real_not_found):>10,}
  Not found 404 (artifact): {artifact_404_count:>10,}  ← Cloudflare/tracker URLs archived by Wayback
  Gone (410)              : {len(cats.get('gone', [])):>10,}
  Forbidden (403)         : {len(cats.get('forbidden', [])):>10,}
  Errors/timeouts         : {len(cats.get('error', [])):>10,}

Sitemap delta:
  New URLs (not in history): {len(new_urls):>10,}
  Dropped from sitemap     : {len(dropped):>10,}
""")

    # robots.txt red flags
    if robots_txt:
        if "Disallow: /" in robots_txt and "Disallow: /\n" in robots_txt:
            print("  !! CRITICAL: robots.txt contains 'Disallow: /' — entire site blocked")
        disallows = [l for l in robots_txt.splitlines() if l.startswith("Disallow:")]
        if disallows:
            print(f"  robots.txt has {len(disallows)} Disallow rules")
            for d in disallows[:5]:
                print(f"    {d}")

    if real_not_found:
        print(f"\nReal 404s ({len(real_not_found)}) — content URLs needing redirect or restore:")
        for r in real_not_found[:20]:
            print(f"  {r['url']}")
        if len(real_not_found) > 20:
            print(f"  ... {len(real_not_found)-20} more in CSV (filter: category=not_found,artifact=false)")

    if real_broken:
        print(f"\nBroken redirects — real content ({len(real_broken)}):")
        for r in real_broken[:10]:
            print(f"  {r['url']}")
            print(f"    → {r['final_url']}  [{r['final_status']}]")

    noindex = [r for r in results if r.get("noindex")]
    if noindex:
        print(f"\nNoindex found on {len(noindex)} URLs:")
        for r in noindex[:10]:
            print(f"  {r['url']}")

    print_crux_section(crux_origin, crux_url)

    if lh_result:
        scores = lh_result.get("scores", {})
        print(f"\nLighthouse (homepage):")
        print(f"  Performance   : {scores.get('performance','?'):>4}/100")
        print(f"  SEO           : {scores.get('seo','?'):>4}/100")
        print(f"  Best Practices: {scores.get('best-practices','?'):>4}/100")
        print(f"  Accessibility : {scores.get('accessibility','?'):>4}/100")
        lcp = lh_result.get("lcp_ms")
        cls = lh_result.get("cls")
        if lcp:
            print(f"  LCP           : {int(lcp):>4}ms")
        if cls is not None:
            print(f"  CLS           : {cls:.3f}")
        seo_issues = lh_result.get("seo_issues", [])
        if seo_issues:
            print(f"\n  SEO audit failures:")
            for issue in seo_issues:
                print(f"    ✗ {issue['title']}")
        print(f"  Full report   : {lh_result.get('report_file')}")

    print(f"\n{'=' * 62}")


def write_csv(results, sitemap_urls, out_prefix):
    path = f"{out_prefix}_urls.csv"
    fields = ["url", "category", "status", "final_status", "final_url",
              "in_sitemap", "is_artifact", "canonical", "title", "noindex"]
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        w.writeheader()
        for r in results:
            r["category"] = categorize(r)
            r["in_sitemap"] = r["url"] in sitemap_urls
            r["is_artifact"] = is_artifact(r["url"])
            w.writerow(r)
    print(f"CSV   → {path}")
    return path


def build_timeline(results: list, url_first_seen: dict) -> dict:
    """Monthly breakdown: for each YYYYMM, count URLs first seen that month by live status."""
    from collections import Counter
    months: dict = {}
    for r in results:
        month = url_first_seen.get(r["url"], "unknown")
        if month == "unknown":
            continue
        if month not in months:
            months[month] = Counter()
        months[month][categorize(r)] += 1
    # Sort and convert to list for JSON serialisation
    return {m: dict(months[m]) for m in sorted(months)}


def write_json(results, historical, sitemap_urls, robots_txt, crux_origin, crux_url,
               lh_result, url_first_seen, slow_sitemaps, cc_included, domain, args, out_prefix):
    cats: dict = {}
    for r in results:
        cats.setdefault(categorize(r), []).append(r)

    summary = {
        "domain": domain,
        "generated": datetime.now().isoformat(),
        "from_date": args.from_date,
        "to_date": args.to_date,
        "historical_url_count": len(historical),
        "sitemap_url_count": len(sitemap_urls),
        "checked_count": len(results),
        "categories": {k: len(v) for k, v in cats.items()},
        "new_urls_count": len(sitemap_urls - historical),
        "dropped_from_sitemap_count": len(historical - sitemap_urls),
        "robots_has_disallow_root": "Disallow: /\n" in (robots_txt or ""),
        "artifact_404_count": sum(1 for r in cats.get("not_found", []) if is_artifact(r["url"])),
        "real_404_count": sum(1 for r in cats.get("not_found", [])
                              if url_content_class(r["url"]) == "content"),
        "asset_404_count": sum(1 for r in cats.get("not_found", [])
                               if url_content_class(r["url"]) == "asset"),
        "real_broken_redirect_count": sum(1 for r in cats.get("broken_redirect", [])
                                          if url_content_class(r["url"]) in ("content", "asset")),
        "top_404": [r["url"] for r in cats.get("not_found", [])
                   if url_content_class(r["url"]) == "content"][:200],
        "asset_404": [r["url"] for r in cats.get("not_found", [])
                      if url_content_class(r["url"]) == "asset"][:50],
        "top_redirected": [
            {"url": r["url"], "to": r["final_url"]}
            for r in cats.get("redirected_ok", [])[:200]
        ],
        "noindex_urls": [r["url"] for r in results if r.get("noindex")][:200],
        "canonical_changed": [
            {"url": r["url"], "canonical": r["canonical"]}
            for r in results
            if r.get("canonical") and r["canonical"].rstrip("/") != r["url"].rstrip("/")
        ][:200],
        "cc_included": cc_included,
        "slow_sitemaps": slow_sitemaps[:20],
        "crux_origin": crux_origin,
        "crux_homepage": crux_url,
        "lighthouse": lh_result if lh_result else None,
        "timeline": build_timeline(results, url_first_seen),
    }
    path = f"{out_prefix}_summary.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(summary, f, indent=2, ensure_ascii=False)
    print(f"JSON  → {path}")
    return path


# ── Main ─────────────────────────────────────────────────────────────────────

async def run(args):
    domain = args.domain.removeprefix("https://").removeprefix("http://").rstrip("/")
    # strip www prefix for collection (CC/Wayback use bare domain)
    bare = domain.removeprefix("www.")

    print(f"\nSEO Migration Audit: {domain}")
    print(f"Historical window  : {args.from_date} → {args.to_date}")

    connector = aiohttp.TCPConnector(limit=args.concurrency + 10)
    async with aiohttp.ClientSession(connector=connector) as session:

        # ── 1. Historical URLs ───────────────────────────────────────────────
        print("\n[1/3] Collecting historical URLs")
        historical: set = set()

        url_first_seen: dict = {}
        if not args.skip_wayback:
            max_pages = args.wayback_pages if args.wayback_pages > 0 else 9999
            wb, wb_timestamps = await fetch_wayback_urls(
                session, bare, args.from_date, args.to_date, max_pages=max_pages)
            historical |= wb
            url_first_seen.update(wb_timestamps)

        cc_included = False
        if not args.skip_cc:
            cc_indices = CC_INDICES[:args.cc_depth]
            cc, cc_timestamps, cc_included = await fetch_commoncrawl_urls(session, bare, cc_indices)
            historical |= cc
            for u, yyyymm in cc_timestamps.items():
                if u not in url_first_seen or yyyymm < url_first_seen[u]:
                    url_first_seen[u] = yyyymm

        # ── 2. Current sitemap + robots ──────────────────────────────────────
        print("\n[2/3] Fetching current sitemap + robots.txt")
        if getattr(args, "skip_sitemap", False) and args.reuse_checks:
            # Reuse sitemap URLs from the previous run's CSV (in_sitemap column)
            _reuse_sm_path = f"{args.reuse_checks}_urls.csv"
            sitemap_urls: set = set()
            slow_sitemaps: list = []
            robots_txt: str = ""
            try:
                import csv as _csv2
                with open(_reuse_sm_path, newline="", encoding="utf-8") as _f2:
                    for _row in _csv2.DictReader(_f2):
                        if _row.get("in_sitemap") == "True":
                            sitemap_urls.add(_row["url"])
                print(f"  [sitemap] reused {len(sitemap_urls):,} URLs from previous run (--skip-sitemap)")
                robots_txt = await fetch_robots(session, domain)
            except FileNotFoundError:
                print(f"  [sitemap] {_reuse_sm_path} not found — fetching fresh")
                (sitemap_urls, slow_sitemaps), robots_txt = await asyncio.gather(
                    fetch_sitemap_urls(session, domain, max_sitemaps=args.max_sitemaps),
                    fetch_robots(session, domain),
                )
        else:
            (sitemap_urls, slow_sitemaps), robots_txt = await asyncio.gather(
                fetch_sitemap_urls(session, domain, max_sitemaps=args.max_sitemaps),
                fetch_robots(session, domain),
            )

        print(f"\nTotal unique historical URLs : {len(historical):,}")

        # ── 3. Live check ────────────────────────────────────────────────────
        to_check = list(historical)
        if args.sample:
            to_check = to_check[:args.sample]

        if args.reuse_checks:
            import csv as _csv
            reuse_path = f"{args.reuse_checks}_urls.csv"
            print(f"\n[3/3] Reusing check results from {reuse_path}")
            prev_checks: dict = {}
            try:
                with open(reuse_path, newline="", encoding="utf-8") as _f:
                    for row in _csv.DictReader(_f):
                        prev_checks[row["url"]] = row
                print(f"  loaded {len(prev_checks):,} previous check results")
            except FileNotFoundError:
                print(f"  WARNING: {reuse_path} not found — falling back to live check")
                args.reuse_checks = None
            if args.reuse_checks:
                # Merge: all reused URLs go into historical so sitemap delta is correct
                historical |= set(prev_checks.keys())
                to_check = list(historical)

                def _parse_status(val: str):
                    """CSV stores status as string; categorize() expects int for HTTP codes."""
                    try:
                        return int(val)
                    except (TypeError, ValueError):
                        return val or "unchecked"

                reused_results = []
                new_urls_to_check = []
                for u in to_check:
                    if u in prev_checks:
                        row = prev_checks[u]
                        reused_results.append({
                            "url": u,
                            "status": _parse_status(row.get("status", "unchecked")),
                            "final_status": _parse_status(row.get("final_status")) if row.get("final_status") else None,
                            "final_url": row.get("final_url") or None,
                            "canonical": row.get("canonical") or None,
                            "title": row.get("title") or None,
                            "noindex": row.get("noindex", "False") == "True",
                        })
                    else:
                        new_urls_to_check.append(u)

                print(f"  {len(reused_results):,} URLs reused · {len(new_urls_to_check):,} new URLs to check live")

                if new_urls_to_check:
                    print(f"  Checking {len(new_urls_to_check):,} new URLs (concurrency={args.concurrency}) ...")
                    sem = asyncio.Semaphore(args.concurrency)
                    tasks = [check_url(session, u, sem, args.deep) for u in new_urls_to_check]
                    new_results = []
                    batch = 500
                    for i in range(0, len(tasks), batch):
                        chunk = await asyncio.gather(*tasks[i:i + batch])
                        new_results.extend(chunk)
                        done = min(i + batch, len(tasks))
                        if done % 5000 == 0 or done == len(tasks):
                            print(f"  {done:,}/{len(tasks):,} new URLs checked...")
                else:
                    new_results = []

                results = reused_results + new_results
        elif args.skip_check:
            print("\n[3/3] Skipping live check (--skip-check)")
            results = [
                {"url": u, "status": "unchecked", "final_status": None,
                 "final_url": None, "canonical": None, "title": None, "noindex": False}
                for u in to_check
            ]
        else:
            print(f"\n[3/3] Checking {len(to_check):,} URLs (concurrency={args.concurrency}, deep={args.deep})")
            sem = asyncio.Semaphore(args.concurrency)
            tasks = [check_url(session, u, sem, args.deep) for u in to_check]
            results = []
            batch = 500
            for i in range(0, len(tasks), batch):
                chunk = await asyncio.gather(*tasks[i:i+batch])
                results.extend(chunk)
                done = min(i + batch, len(tasks))
                if done % 2000 == 0 or done == len(tasks):
                    print(f"  {done:,}/{len(tasks):,} checked...")

        # ── 4. CrUX Core Web Vitals ──────────────────────────────────────────
        print("\n[4/4] Fetching CrUX Core Web Vitals...")
        crux_origin, crux_url = await asyncio.gather(
            fetch_crux_origin(session, domain, args.crux_key),
            fetch_crux_history(session, f"https://{domain}/", args.crux_key),
        )
        if crux_origin:
            print(f"  [crux] origin data fetched — overall: {crux_origin.get('overall_category', '?')}")
        else:
            print("  [crux] no origin data (may need --crux-key or insufficient traffic)")

    # ── 5. Lighthouse (optional, runs outside session to avoid connection conflicts) ──
    lh_result: dict = {}
    if args.lighthouse:
        print("\n[5/5] Lighthouse audit...")
        lh_result = run_lighthouse(f"https://{domain}/", args.output)

    # ── Report ───────────────────────────────────────────────────────────────
    print_report(domain, results, historical, sitemap_urls, robots_txt,
                 crux_origin, crux_url, lh_result, args)
    write_csv(results, sitemap_urls, args.output)
    write_json(results, historical, sitemap_urls, robots_txt, crux_origin, crux_url,
               lh_result, url_first_seen, slow_sitemaps, cc_included, domain, args, args.output)


def main():
    ap = argparse.ArgumentParser(
        description="SEO migration audit — compares historical URLs vs current site"
    )
    ap.add_argument("domain", help="Domain to audit (e.g. example.com or https://example.com)")
    ap.add_argument("--from-date", default="20250101", metavar="YYYYMMDD",
                    help="Historical window start (default: 20250101)")
    ap.add_argument("--to-date", default="20260701", metavar="YYYYMMDD",
                    help="Historical window end for Wayback CDX (default: 20260701)")
    ap.add_argument("--concurrency", type=int, default=30,
                    help="Parallel URL checks (default: 30)")
    ap.add_argument("--output", default="report",
                    help="Output file prefix (default: report)")
    ap.add_argument("--skip-check", action="store_true",
                    help="Collect URLs only, skip live HTTP checks")
    ap.add_argument("--skip-wayback", action="store_true",
                    help="Skip Wayback CDX collection")
    ap.add_argument("--skip-cc", action="store_true",
                    help="Skip Common Crawl collection")
    ap.add_argument("--cc-depth", type=int, default=len(CC_INDICES), metavar="N",
                    help=f"Number of CC indices to query (default: all {len(CC_INDICES)})")
    ap.add_argument("--deep", action="store_true",
                    help="Use GET + HTML parse for canonical/title/noindex (slower)")
    ap.add_argument("--wayback-pages", type=int, default=200, metavar="N",
                    help="Max Wayback CDX pages to fetch (500 collapsed URLs/page, default: 200 = ~100k URLs). "
                         "Use 0 to fetch all pages (can be slow for large sites).")
    ap.add_argument("--sample", type=int, default=0, metavar="N",
                    help="Only check first N URLs (for quick tests)")
    ap.add_argument("--max-sitemaps", type=int, default=200, metavar="N",
                    help="Max sub-sitemaps to fetch (default: 200). "
                         "Large news sites may have 400+ — raise if you want full coverage.")
    ap.add_argument("--lighthouse", action="store_true",
                    help="Run Lighthouse headless on the homepage and include scores in report. "
                         "Requires Chrome and npx/lighthouse. Adds ~60s.")
    ap.add_argument("--reuse-checks", default=None, metavar="PREFIX",
                    help="Reuse live-check results from a previous run's _urls.csv. "
                         "URLs not in the previous run are checked fresh. "
                         "Use with --skip-cc / --skip-wayback / --skip-sitemap to preserve recent data. "
                         "Example: --reuse-checks reports/example_v1")
    ap.add_argument("--skip-sitemap", action="store_true",
                    help="Skip sitemap fetch; reuse in_sitemap column from --reuse-checks CSV. "
                         "Use when sitemap data is fresh enough (e.g. fetched < 48h ago).")
    ap.add_argument("--crux-key", default=None, metavar="KEY",
                    help=(
                        "Google API key for CrUX History API (25-week Core Web Vitals history). "
                        "Without key: tries PageSpeed Insights (rate-limited, latest snapshot only). "
                        "To get a free key: "
                        "1) console.cloud.google.com → New project "
                        "2) Enable 'Chrome UX Report API' "
                        "3) Credentials → Create API key "
                        "Free tier: 150 queries/day, enough for audits."
                    ))
    args = ap.parse_args()
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
