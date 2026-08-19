#!/usr/bin/env python3
"""Re-fetch Wayback CDX timestamps for existing URLs and inject timeline into summary JSON."""

import asyncio
import csv
import json
import sys
from collections import Counter
from pathlib import Path

import aiohttp

CDX_API = "https://web.archive.org/cdx/search/cdx"
PAGE_SIZE = 500


async def fetch_wayback_timestamps(session, domain, from_date, to_date, max_pages):
    url_first_seen: dict = {}
    UA = "Mozilla/5.0 (compatible; seo-audit/1.0)"
    page = 0
    resume_key = None

    while max_pages == 0 or page < max_pages:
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
                async with session.get(CDX_API, params=params,
                                       timeout=aiohttp.ClientTimeout(total=90),
                                       headers={"User-Agent": UA}) as r:
                    if r.status == 429:
                        wait = 30 * (attempt + 1)
                        print(f"  [wayback] 429 rate limit, waiting {wait}s")
                        await asyncio.sleep(wait)
                        continue
                    if r.status != 200:
                        print(f"  [wayback] HTTP {r.status} on page {page}")
                        break
                    text = await r.text()
                    break
            except Exception as e:
                print(f"  [wayback] error page {page} attempt {attempt+1}: {e}")
                await asyncio.sleep(5)

        if not text:
            break

        lines = text.strip().splitlines()
        if not lines:
            break

        last = lines[-1]
        if "\t" not in last and not last.startswith("http"):
            resume_key = last
            data_lines = lines[:-1]
        else:
            resume_key = None
            data_lines = lines

        for line in data_lines:
            parts = line.split(" ")
            if len(parts) < 3:
                continue
            url, status, timestamp = parts[0], parts[1].strip(), parts[2].strip()
            if url.startswith("http") and len(timestamp) >= 6 and url not in url_first_seen:
                url_first_seen[url] = timestamp[:6]  # YYYYMM

        page += 1
        print(f"  [wayback] page {page}: +{len(data_lines)} lines (timestamps: {len(url_first_seen):,})", flush=True)

        if resume_key is None:
            break

    print(f"  [wayback] done: {len(url_first_seen):,} timestamp records across {page} pages")
    return url_first_seen


def build_timeline(url_first_seen: dict, status_map: dict) -> dict:
    timeline: dict = {}
    for url, ym in url_first_seen.items():
        if ym == "unknown":
            continue
        cat = status_map.get(url, "other")
        if ym not in timeline:
            timeline[ym] = Counter()
        timeline[ym][cat] += 1
    # serialise
    return {ym: dict(c) for ym, c in sorted(timeline.items())}


async def main():
    if len(sys.argv) < 2:
        print("Usage: inject_timeline.py <prefix> [max_pages]", file=sys.stderr)
        print("  Example: inject_timeline.py reports/example_full 500", file=sys.stderr)
        sys.exit(1)
    prefix = sys.argv[1]
    summary_path = Path(f"{prefix}_summary.json")
    urls_path = Path(f"{prefix}_urls.csv")

    summary = json.loads(summary_path.read_text())
    domain = summary["domain"]
    from_date = summary["from_date"]
    to_date = summary["to_date"]
    max_pages = int(sys.argv[2]) if len(sys.argv) > 2 else 500

    print(f"[inject_timeline] domain={domain} from={from_date} to={to_date} max_pages={max_pages}")

    # Build status map from existing CSV
    status_map: dict = {}
    if urls_path.exists():
        with open(urls_path, newline="", encoding="utf-8") as f:
            for row in csv.DictReader(f):
                status_map[row["url"]] = row["category"]
    print(f"[inject_timeline] loaded {len(status_map):,} URL statuses from CSV")

    connector = aiohttp.TCPConnector(limit=5)
    async with aiohttp.ClientSession(connector=connector) as session:
        url_first_seen = await fetch_wayback_timestamps(session, domain, from_date, to_date, max_pages)

    timeline = build_timeline(url_first_seen, status_map)
    print(f"[inject_timeline] timeline months: {sorted(timeline.keys())}")

    summary["timeline"] = timeline
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"[inject_timeline] wrote timeline ({len(timeline)} months) into {summary_path}")


if __name__ == "__main__":
    asyncio.run(main())
