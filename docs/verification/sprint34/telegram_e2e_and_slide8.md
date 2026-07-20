# Sprint 34 — Telegram E2E + honest Slide 8 reconciliation

**Date:** 2026-07-16  
**Project:** Marketing Radar  
**Runtime:** app v4.4.0, Web `:8800`, one supervised Telegram poller

## 1. Live Telegram evidence

The prior runtime was not healthy:

- two independent `app.services.telegram_bot` processes were polling the same bot;
- both emitted repeated `getUpdates http 409` warnings;
- `daily_chain` used an in-memory fake sender;
- six rows in `telegram_event_notifications` were recorded as `sent`/`digest` even though no network call happened (`message_id=1`).

Sprint 34 structural fixes:

1. `PollerLease` is an atomic single-owner lock. A second daemon exits before touching Telegram.
2. Polling startup runs redacted `getWebhookInfo`; if a webhook exists it is deleted without dropping updates.
3. Owner setting `telegram_live_push_enabled` controls real delivery. Disabled mode is explicitly `simulated`, never `sent`.
4. Outbox claim is atomic and occurs before the network call. `simulated` may upgrade once to `pending`; delivered rows are immutable dedup barriers.
5. Ambiguous transport failures become `send_unknown` and are not automatically retried.
6. Known legacy fake cohort IDs 1–6 was reclassified by a fail-closed migration only after exact fingerprint match.
7. Inline callback payloads are capped at Telegram's 64 UTF-8 byte limit; callback identity comes from `callback_query.from`, not the bot-authored message.

Live proof:

- one poller PID remained; a second process returned `poller already running` and exited 0;
- >30 s long-poll observation produced no 409;
- webhook preflight reported no configured webhook;
- two bounded daily-chain kinds were live-proven: `rate_hike` and a real `opportunity_T30` campaign;
- each first run produced `sent=1`, `failed=0`, and a real Telegram `message_id`;
- each immediate identical run produced `sent=0`, `skipped=1`;
- DB has six distinct delivery triples: two `sent`, four legacy rows still honestly `simulated`;
- `telegram_live_push_enabled=true` is persisted for the next cron;
- token was neither read into chat nor printed.

## 2. Regression evidence

- Sprint 34 focused tests: **12/12**
- Previous Telegram Phase 4 tests: **49/49**
- Settings tests: **14/14**
- Full project regression: **251/251**
- Web health: `{"status":"ok","app":"Маркетинговый радар","version":"4.4.0"}`

One stale Sprint 31 test expected PDF export to fail. Sprint 33 had already made PDF valid; the test now checks `xml → 400` and `pdf → 200 application/pdf`.

## 3. Slide 8 source accounting

The source is `Desktop/SberAIHack_Marketing_Radar_v3.pptx`, slide 8.
Its headings claim 15 Web screens and 17 Backend modules, but the actual bullet lists contain 14 and 14 respectively. This audit scores the **37 named bullets** (`14 Web + 9 Telegram + 14 Backend`). The four unnamed headline items are not invented.

Legend: ✅ exact/current; ⚠️ partial or not live-proven; ❌ missing.

### Web SPA — 14 named bullets

| # | Slide 8 promise | Status | Current evidence |
|---:|---|:---:|---|
| 1 | Dashboard matrix competitors × products | ✅ | `/matrix`, 199 products × 4 populated banks × 9 categories |
| 2 | Competitor cards with rate history | ✅ | product history API/page, 223 changes |
| 3 | Our products vs competitors | ✅ | `/compare` side-by-side bank/category/segment comparison |
| 4 | Alert feed with filters | ✅ | `/alerts`, pagination/filtering, 223 alerts |
| 5 | Draft approval workflow | ✅ | `/scripts`, draft→review→approved/rejected→published, RBAC/audit |
| 6 | Competitor reviews / sentiment | ✅ | 40 reviews, 53 sentiment signals |
| 7 | CBR/FAS regulatory feed | ✅ | `/regulatory`, 12 stored publications; FAS upstream remains unreliable but the feed surface exists |
| 8 | Macro strip / key rate | ✅ | 3 macro indicators on dashboard |
| 9 | Audit journal PDF/Excel export | ✅ | UI + CSV/XLSX/PDF, Cyrillic PDF verified |
| 10 | Recommendation effectiveness | ✅ | `/effectiveness`, compliance/win-back/ack widgets |
| 11 | Opportunity windows registry | ✅ | 5 campaigns, lifecycle stages, 2 win-back actions |
| 12 | Lite A/B visualization | ✅ | `/lite-ab`, persisted simulations and winner override |
| 13 | Admin area | ✅ | users, competitors, CSV upload, settings, audit |
| 14 | Desktop + mobile responsive layout | ✅ | Sprint 33 mobile audit at 375×812 plus desktop layouts |

**Web total: 14 ✅ / 0 ⚠️ / 0 ❌.**

### Telegram bot — 9 bullets

| # | Slide 8 promise | Status | Current evidence |
|---:|---|:---:|---|
| 1 | Competitor-change notifications | ✅ | Real daily-chain `rate_hike` push; immediate rerun dedup-skipped |
| 2 | Regulatory publication notifications | ❌ | Regulatory Web feed exists, but no Telegram notification kind/routing |
| 3 | Mass-negative notifications | ⚠️ | Detector + routing + live transport are wired; no real negative-spike event has fired live |
| 4 | Field intake text/voice | ⚠️ | Text flow exists; voice is only `voice_logged`, no transcription; field_reports=0 |
| 5 | `/status`, `/alerts`, `/drafts` | ⚠️ | `/status` exists; functional commands are singular `/alert` and generator `/script`, not exact `/alerts`/`/drafts` |
| 6 | Inline quick-action buttons | ✅ | Role picker live; outbound callback byte/identity contracts fixed and tested |
| 7 | Telegram ID + role authentication | ✅ | One active admin, live `/start` history, RBAC stored in DB |
| 8 | T-30/T-14/T-7 alerts | ✅ | Lifecycle/routing/dedup/live switch ready; real T-30 daily-chain canary sent once and identical replay skipped |
| 9 | Lite A/B winner alert | ❌ | Web winner exists; no outbound notification kind |

**Telegram total: 4 ✅ / 3 ⚠️ / 2 ❌.**

### Backend agent — 14 named bullets

| # | Slide 8 promise | Status | Current evidence |
|---:|---|:---:|---|
| 1 | Cron 09:00 MSK | ⚠️ | Daily cron exists but is scheduled for 04:00 MSK |
| 2 | Parser for 5 banks / product families | ⚠️ | 199 products across 4 populated banks, not 5 |
| 3 | LLM normalization via OpenRouter/Anthropic | ❌ | No provider integration in `app/`; no provider credential contract |
| 4 | Configurable significance detector | ✅ | Rules UI/JSON + 222 events |
| 5 | Routed alert generator | ✅ | 223 alerts + role matrix + real Telegram delivery + DB dedup |
| 6 | Draft generator, 3–5 variants + risks | ⚠️ | Two A/B variants, not 3–5; default generator is a canned stub; risk output incomplete |
| 7 | Script Rewriter | ⚠️ | Service/workflow exists, but production default is `stub_llm_call`; 14 current rows are test/demo workflow rows, not proof of live LLM generation |
| 8 | Sentiment + RSS monitor | ✅ | 53 signals, 40 reviews, CBR/Sravni feeds |
| 9 | Promo Lifecycle Tracker | ✅ | monitoring→T-30/T-14/T-7→win-back |
| 10 | Win-Back Window Detector | ✅ | 2 actions |
| 11 | Strategy Simulator Lite A/B | ✅ | Web simulator + persisted scores/winner |
| 12 | Compliance pre-check | ✅ | 54 deterministic rules, UI/API/Telegram command |
| 13 | Feedback loop | ⚠️ | UI/API/weekly groom exist, but feedback_log=0 and no demonstrated calibration loop |
| 14 | SQLite WAL + JSON audit | ✅ | WAL and 65 audit rows |

**Backend total: 8 ✅ / 5 ⚠️ / 1 ❌.**

### Strict total across the 37 named bullets

| Block | ✅ | ⚠️ | ❌ | Total |
|---|---:|---:|---:|---:|
| Web SPA | 14 | 0 | 0 | 14 |
| Telegram bot | 4 | 3 | 2 | 9 |
| Backend agent | 8 | 5 | 1 | 14 |
| **Total** | **26** | **8** | **3** | **37** |

- Exact: **26/37 = 70%**
- Partial: **8/37 = 22%**
- Missing: **3/37 = 8%**

The separate role model is **4/4 implemented**.

## 4. Final block before jury demo

The final demo-critical block is **a real provider-backed AI core**, not another Web page.

Why this outranks the remaining Telegram cosmetics:

- the pitch says “AI agent”, “LLM normalization”, “3–5 drafts + risks”, and “Script Rewriter”;
- current `script_rewriter.py` defaults to `stub_llm_call`;
- no OpenRouter/Anthropic client or owner-secret contract exists in Marketing Radar;
- current scripts and Lite A/B rows are deterministic/test/demo data, not live LLM proof.

Definition of done for the last block:

1. owner-scoped provider key/model setting, masked and separate from Ouroboros credentials;
2. one minimal provider client with timeout, redaction, cost/error envelope, and dependency injection;
3. normalization of one real competitor event;
4. generation of 3–5 draft variants with explicit risks;
5. every variant passes the existing 54-rule compliance pre-check;
6. one live `/script` flow persists the result and displays it in `/scripts`;
7. one Lite A/B winner produces the missing Telegram winner alert;
8. tests use a fake provider; one owner-approved live canary proves the real provider path.

After that, the remaining slide mismatches are polish/scope alignment: plural command aliases, regulatory push, voice transcription, fifth bank, feedback data, and either changing cron to 09:00 or correcting the slide.

## 5. Durable evidence manifest

- `raw_verification.json` — `b2d86175030ec9d59e5f05cfc423af21320bcb88b45d1916b6e5f598f400ea6d`
- `live_canary_opportunity_t30.json` — `3d97b2e056a4740916c4ee867fc3eb5eeb34f285baf5cd257c5b7a9f8f54deab`
- `opportunity_t30_dedup_replay.json` — `4c70edddda3dfc38da199a54d0fbaeec88f4fd9a23e17a38e6267f4b5e6cd6c6`
- `dedup_replay.json` (rate_hike) — `af0ce44ed3d13f6041ef294bfdc103aa829187eb395d223b353802dac96d06f5`
- `full_unittest.txt` — `0b6178e9f09bd64f8697a9ef08754e2b7f2020cc97d75e219e11940b01a58496`

`raw_verification.json` contains a SHA-256 source manifest because this owner workspace is not a Git repository.
