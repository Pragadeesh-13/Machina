# Demo GIFs

Latest full-run captures are extracted from `run-b5173651` (`slugify_title` feature,
recorded 2026-12-24). Raw recording is gitignored at
`.machina/recordings/machina-full-run-demo-2026-12-24.mp4` (2560×1440, 30 fps,
16m 43s; first 4s of pre-launch desktop trimmed).

| GIF | Clip in clean video | Speed | Output |
| :--- | :---: | :---: | :--- |
| [`machina-run-request-planning.gif`](./machina-run-request-planning.gif) | 0s → 56s | 4× | 14s, 900px wide |
| [`machina-run-plan-review.gif`](./machina-run-plan-review.gif) | 340s → 535s | 10× | 19.5s, 820px wide |
| [`machina-run-executor-verification.gif`](./machina-run-executor-verification.gif) | 560s → 720s | 10× | 16s, 820px wide |
| [`machina-run-complete-summary.gif`](./machina-run-complete-summary.gif) | 850s → 1000s | 10× | 15s, 820px wide |

Real TUI footage, resized and palette-optimized with FFmpeg (`setpts=PTS/<speed>`,
`fps=12`, `palettegen/paletteuse`); no mocked UI.

## T3-driven LangGraph orchestration demo (2026-12-25)

Real end-to-end recording of `run-t3-demo-041727` (`mask_email` on `Test_Projects/greeting-kit`):
[`t3-langgraph-orchestration-demo.mp4`](./t3-langgraph-orchestration-demo.mp4) (3m 10s, 1440x900,
15 fps). Shows the branch/commit, all 10 offline orchestration tests passing, a live
`machina orchestrate` run with Plan / Tester / Exec T3 Code threads (`opencode` /
`opencode-go/deepseek-v4.1-flash`), Docker DoD + holdout verification, merge, the persistent
worker registry, event timeline, live T3 thread states, implemented code, and AC report.
Reproduce with `.\\.venv\\Scripts\\python.exe docs\\demo_t3_orchestration.py`.
