# seo-audit

Forensic SEO migration audit tool. Compares a site's historical URL inventory
(Wayback Machine CDX + Common Crawl) against its current live state and
generates a defensible HTML report.

## Requirements

- Python 3.11+
- Node.js + npx (optional — only for `--lighthouse`)
- Chrome/Chromium (optional — only for `--lighthouse`)

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Quick start

```bash
# Full first run (~30–120 min depending on site size)
python3 audit.py example.com \
  --from-date 20250101 --to-date 20260701 \
  --deep --lighthouse \
  --output reports/example_v1

# Generate HTML report
python3 report_gen.py reports/example_v1
# → reports/example_v1_report.html

# Add monthly timeline chart to report
python3 inject_timeline.py reports/example_v1
python3 report_gen.py reports/example_v1
```

Open `reports/example_v1_report.html` in a browser. Print to PDF from browser
print dialog (File → Print → Save as PDF).

## Incremental re-run

After fixes are applied, reuse previous HTTP checks and only re-check changed
URLs:

```bash
python3 audit.py example.com \
  --from-date 20250101 --to-date 20260701 \
  --deep --lighthouse \
  --reuse-checks reports/example_v1 \
  --output reports/example_v2
```

## CrUX field data (optional)

Without an API key the tool falls back to PageSpeed Insights (rate-limited,
latest snapshot only). For 25-week real-user Core Web Vitals history:

1. [console.cloud.google.com](https://console.cloud.google.com) → New project
2. Enable **Chrome UX Report API**
3. Credentials → Create API key (free tier: 150 queries/day)

```bash
python3 audit.py example.com --crux-key YOUR_KEY ...
```

## Key flags

| Flag | Default | Notes |
|------|---------|-------|
| `--deep` | off | GET + HTML parse for canonical/noindex. Always use. |
| `--lighthouse` | off | Lighthouse scores on homepage. Requires Chrome + npx. Adds ~60s. |
| `--wayback-pages N` | 200 | 500 URLs/page → default ~100k URLs. Set 0 for all pages. |
| `--max-sitemaps N` | 200 | Large news sites may have 400+. |
| `--concurrency N` | 30 | Parallel HTTP checks. Lower if the target rate-limits. |
| `--reuse-checks PREFIX` | — | Reuse `_urls.csv` from a previous run. |
| `--skip-wayback` | off | Skip Wayback CDX collection. |
| `--skip-cc` | off | Skip Common Crawl collection. |
| `--skip-sitemap` | off | Skip sitemap fetch; reuse from `--reuse-checks` CSV. |
| `--sample N` | 0 | Check only first N URLs (quick smoke test). |

## Output files

For `--output reports/example_v1`:

| File | Contents |
|------|----------|
| `reports/example_v1_summary.json` | Aggregate counts, scores, slow sitemaps |
| `reports/example_v1_urls.csv` | Every URL: status, canonical, noindex, in_sitemap |
| `reports/example_v1_lighthouse.json` | Full Lighthouse JSON |
| `reports/example_v1_report.html` | Customer-facing HTML report |

`reports/` is gitignored. Customer data never commits.
