# Machina Thread Reuse — Exact Token Usage Evidence

This directory records **exact, non-estimated** token usage measurements comparing Machina's **before** workflow (fresh T3 Code threads per run) against the **after** workflow (separate reusable planning and execution threads).

![Machina Thread Reuse — Exact Token Usage Evidence](./thread-reuse-tokens.svg)

## Sources (Reproducible)

- **Daily buckets & cost:** `t3 usage tokens --since 2026-12-20 --until 2026-12-22` (captured `2026-12-22T13:46:02Z`)
- **Per-turn cold vs warm entry tokens:** session `transcript.jsonl` (`07d89d0d-6f72-4bd9-9038-d336e925315b`)
- **Structured raw data:** [`thread-reuse-tokens.json`](./thread-reuse-tokens.json)

## 1. Before vs After Daily Comparison (`gemini-4-helium`)

| Metric | Before · Dec 21 (10 fresh threads) | After · Dec 22 (1 reused thread) | Delta |
| :--- | ---: | ---: | ---: |
| Sessions / Requests | 10 / 384 | 1 / 108 | — |
| Uncached Input Tokens | 5,735,907 | 338,197 | −94.1% total |
| **Uncached Input / Request** | **14,937** | **3,131** | **−79.0%** |
| Cached Input Tokens | 62,648,529 | 10,465,306 | — |
| **Cache Hit Rate** | **91.6%** | **96.9%** | **+5.3 pts** |
| Output Tokens | 226,592 | 64,932 | — |
| API-Equivalent Cost | $15.00 | $1.78 | −88.1% total |
| **API Cost / Request** | **$0.0391** | **$0.0165** | **−57.8%** |
| Cache Savings (USD) | $89.27 | $14.91 | — |

## 2. Exact First-Call Context Load: Cold vs Warm Turns

Measured from each user turn's **first** `PLANNER_RESPONSE` in `transcript.jsonl`:

| Turn | State | 1st Call Uncached In | 1st Call Cached In | Total In | Total Cached | Total Out |
| :---: | :---: | ---: | ---: | ---: | ---: | ---: |
| T1 | cold | 16,703 | 0 | 16,703 | 0 | 31 |
| T2 | cold | 16,958 | 0 | 168,832 | 3,363,779 | 25,908 |
| T3 | warm | 3,700 | 95,331 | 16,114 | 587,903 | 1,703 |
| T4 | warm | 2,740 | 101,357 | 60,078 | 2,566,621 | 16,336 |
| T5 | warm | 3,285 | 129,710 | 13,649 | 659,727 | 2,456 |
| T6 | warm | 2,201 | 134,766 | 27,500 | 1,531,620 | 6,913 |
| T7 | warm | 2,678 | 147,159 | 15,350 | 760,351 | 8,182 |
| T8 | warm | 2,310 | 158,318 | 7,964 | 318,866 | 1,654 |

- **Cold-start average (T1–T2):** `16,831` uncached tokens (`0` cached)
- **Warm reused average (T3–T8):** `2,819` uncached tokens (**−83.3%** uncached input on turn entry)
