# reports/

This directory contains audit output for each domain run. Its contents are gitignored.

## Naming convention

```
{domain}_{run}_summary.json     aggregate counts, scores, slow sitemaps
{domain}_{run}_urls.csv         every historical URL with status, canonical, noindex, in_sitemap
{domain}_{run}_lighthouse.json  full Lighthouse JSON (required for LCP root cause section)
{domain}_{run}_report.html      customer-facing HTML report
```

Example: `reports/example_v1_summary.json`

## What is gitignored

- `*.csv` — URL lists (can be 50MB+, contain customer URL inventory)
- `*.json` — audit summaries and Lighthouse dumps
- `*.html` — generated reports (customer deliverables)
- `*.pdf` — printed reports

This README is the only tracked file in this directory.
