# SEO Audit — Claude Skill

This directory contains a forensic SEO migration audit tool. When the user asks to run an SEO audit, generate a report, or interpret results, apply the knowledge in this file.

---

## What this tool does

Compares a site's historical URL inventory (from Wayback Machine CDX + Common Crawl) against its current live state. Quantifies what was lost, what redirected, what broke, and what cannot rank — in numbers a search engine engineer can verify independently.

It is **not** a generic crawler. It is a migration forensics tool.

---

## Run recipes

### First full run (new domain)
```bash
python3 audit.py example.com \
  --from-date 20250101 --to-date 20260701 \
  --deep --lighthouse \
  --output reports/example_v1
```

### Incremental re-run (after fixes)
```bash
python3 audit.py example.com \
  --from-date 20250101 --to-date 20260701 \
  --deep --lighthouse \
  --reuse-checks reports/example_v1 \
  --output reports/example_v2
```

### Skip slow steps (quick re-check)
```bash
python3 audit.py example.com \
  --skip-wayback --skip-cc --skip-sitemap \
  --reuse-checks reports/example_v1 \
  --deep \
  --output reports/example_v2
```

### Generate HTML report
```bash
python3 report_gen.py reports/example_v1
# Writes: reports/example_v1_report.html
```

### Add timeline (monthly URL history chart)
```bash
python3 inject_timeline.py reports/example_v1
python3 report_gen.py reports/example_v1
```

### With CrUX field data (requires free Google API key)
```bash
python3 audit.py example.com --crux-key YOUR_KEY ...
```

---

## Key flags explained

| Flag | When to use |
|------|-------------|
| `--deep` | Always — enables GET + HTML parse for canonical/noindex. Without it, only HTTP status is checked. |
| `--lighthouse` | First run or after major changes. Adds ~60s. Lab data only — high variance. |
| `--reuse-checks PREFIX` | Incremental runs. Reuses previous URL statuses; only checks new URLs fresh. |
| `--skip-sitemap` | When sitemap was fetched < 48h ago and hasn't changed. |
| `--wayback-pages N` | Default 200 (~100k URLs). Set 0 for full crawl (slow on large sites). |
| `--max-sitemaps N` | Default 200. Large news sites may have 400+; raise for full coverage. |
| `--crux-key KEY` | Google API key for 25-week real-user Core Web Vitals history. Without it, falls back to PSI (rate-limited). |

---

## Output files

For a run with `--output reports/example_v1`:

| File | Contents |
|------|----------|
| `reports/example_v1_summary.json` | Aggregate counts, Lighthouse scores, slow sitemaps, canonical sample |
| `reports/example_v1_urls.csv` | Every historical URL with: status, category, canonical, noindex, in_sitemap |
| `reports/example_v1_lighthouse.json` | Full Lighthouse JSON (needed for LCP root cause analysis in report) |
| `reports/example_v1_report.html` | Final customer-facing HTML report |

---

## Domain knowledge — what the numbers mean

### URL Preservation Rate
`(alive + redirected_ok) / historical_url_count`

- **≥90%**: healthy migration
- **70–89%**: significant losses — investigate
- **<70%**: severe — likely to cause measurable traffic impact

**Caveat when `--reuse-checks` is used:** statuses from previous run are included in "alive/redirected" counts. The rate is an upper bound until a full fresh check is run.

### Canonical mismatch
A URL returns 200 OK (content visible) but its `<link rel="canonical">` points to a **different** URL. Google is likely to consolidate ranking signals toward the canonical — not the actual article URL.

This is **not** a redirect. The page serves content but tells Google "don't index me."

Severity levels (computed by `_classify_canonical`):
- **CRITICAL — canonical points to Privacy Policy**: widespread theme/plugin bug; likely caused by canonical generation logic (theme, SEO plugin, or custom middleware)
- **CRITICAL — canonical points to Homepage**: same severity
- **External domain canonical**: ranking signals flow off-site
- **Category change (slug preserved)**: likely migration artifact
- **Cross-page canonical (different article path)**: verify per-post Yoast/RankMath settings
- **Expected normalization (http→https / www / trailing slash)**: not a problem

### noindex
A URL returns 200 OK and has `<meta name="robots" content="noindex">`. Cannot appear in Google search results regardless of other signals.

- **Tags / Categories noindex**: expected (WordPress SEO standard practice)
- **Author pages noindex**: expected
- **Articles / Content noindex**: **investigate immediately** — SEO plugin post-type visibility setting

### Redirect integrity
`redirected_ok / (redirected_ok + broken_redirect)`

A broken redirect chains to a non-200 destination. The authority transfer is incomplete. Fix: collapse to a direct 301 to a live 200 URL.

### LCP (Largest Contentful Paint)
Lab data from one Lighthouse run. **High variance** — can differ 2–3× between runs on the same page.

- **≤2,500ms**: Good
- **2,500–4,000ms**: Needs Improvement
- **>4,000ms**: Poor (loses Page Experience ranking advantage)

**Never attribute traffic changes to LCP without CrUX field data.** Use `--crux-key` to fetch 25-week real-user measurements.

### Slow sitemaps
Sitemaps responding >3s measured during the audit run. Pattern: `cf-cache-status: EXPIRED` in response headers = Cloudflare not caching, request falls through to WordPress.

Do not say "Googlebot will skip them." Say: "may delay processing of large sitemap files."

---

## Language rules (for report writing)

These rules exist because a technically rigorous customer will challenge overconfident claims.

| Do say | Do NOT say |
|--------|-----------|
| "Google is likely to consolidate ranking signals toward the canonical URL" | "Ranking signals flow to the canonical" |
| "likely caused by canonical generation logic (theme, SEO plugin, or custom middleware)" | "likely WordPress theme bug" or "likely Yoast bug" |
| "The sitemap structure is consistent with Yoast SEO. Dynamic generation after cache expiration is a common configuration." | "Yoast generates sitemaps dynamically from the database" |
| "may delay processing of large sitemap files" | "Googlebot will skip slow sitemaps" |
| "This is Lighthouse lab data from a single controlled page load" | "The site has poor performance" |
| "Field data (CrUX) is required before attributing traffic changes to Core Web Vitals" | "Traffic dropped because of LCP" |
| "Wayback Machine and Common Crawl are samples of the web, not complete inventories" | "We found all historical URLs" |
| "Response headers show X — confirm in Cloudflare dashboard before acting" | Prescribe infrastructure changes without confirmation |

**Inference vs measurement:** always distinguish. HTTP status, canonical tag, noindex — these are measured. Root cause of LCP, which plugin caused a canonical bug — these are inferences. Label them accordingly.

---

## Report defensibility checklist

Before delivering a report, verify each item:

1. **robots.txt** — is the section dynamic (from `robots_has_disallow_root` field) or hardcoded? Hardcoded rules are wrong for any other domain.
2. **Slow sitemaps** — is timing from this run or a previous one (patched via `--skip-sitemap`)? Add caveat if stale.
3. **Common Crawl provenance** — only say "Common Crawl" in executive summary if `cc_url_count > 0`.
4. **Preservation rate** — if `unchecked_count > 0`, the rate includes reused statuses. State this explicitly.
5. **Canonical count** — use `sum(canonical_by_severity.values())` from CSV, not the summary list (capped at 200).
6. **LCP in scorecard** — add "(single run — high variance)" to the Infrastructure note.
7. **Privacy Policy canonical count** — add "across all URL statuses (404s, redirects, alive)" to avoid implying all are live articles.
8. **Artifact filter caveat** — if `--reuse-checks` was used, collection-time filtering differs from report-time filtering. Note this.

---

## How to run an audit for a new customer

1. Ask for: domain name, approximate migration date (to bound the historical window), whether they want Lighthouse and/or CrUX (need API key)
2. Set `--from-date` to ~12 months before migration, `--to-date` to today
3. First run: `--deep --lighthouse` — expect 30–120 minutes depending on URL count
4. Generate report: `python3 report_gen.py reports/{domain}_v1`
5. Review against the defensibility checklist above before delivering
6. After customer fixes: incremental run with `--reuse-checks` to show improvement delta

---

## Files that must NOT be committed

- `reports/*.csv` — customer URL data (may contain thousands of private URLs)
- `reports/*.json` — audit summaries (contain customer infrastructure details)
- `reports/*.html` — final reports (customer deliverables)
- `.env` — API keys

The `reports/` directory is gitignored except for `.gitkeep`.
