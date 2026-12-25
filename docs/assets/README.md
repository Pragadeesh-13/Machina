# Demo GIFs

Real terminal UI captures of the LangGraph-orchestrated Machina TUI (`1440×900`,
15 fps, Catppuccin Mocha), resized to 960px wide and palette-optimized with FFmpeg
(`fps=12`, two-pass `palettegen/paletteuse`); no mocked UI.

## Full-Sprint Demo GIFs (2026-12-25)

Extracted from a live two-task feature sprint (`run-0c45d6f7`, raw capture gitignored at
`.machina/recordings/tui-demo-raw2.mp4`):

| GIF | Stage | Clip | Speed |
| :--- | :--- | :---: | :---: |
| [`machina-run-request-planning.gif`](./machina-run-request-planning.gif) | Request → live Plan Orchestrator & task drafting | 0s → 80s | 5.0× |
| [`machina-run-plan-review.gif`](./machina-run-plan-review.gif) | Stories & ACs, DoR & DoD, Events tour & Confirm | 94s → 118s | 1.6× |
| [`machina-run-executor-verification.gif`](./machina-run-executor-verification.gif) | Parallel Tester + Exec worktrees, Docker verification, anti-slop & merge | 118s → 184s | 4.0× |
| [`machina-run-complete-summary.gif`](./machina-run-complete-summary.gif) | Completed sprint overview, tab tour & Markdown report | 303s → 329s | 1.6× |

## Fast Mode Demo GIF (2026-12-25)

Extracted from a live Fast Mode burst (`run-ba1f11f0`, raw capture gitignored at
`.machina/recordings/tui-fast-raw7.mp4`):

| GIF | Stage | Clip | Speed |
| :--- | :--- | :---: | :---: |
| [`machina-fast-mode.gif`](./machina-fast-mode.gif) | Toggle Fast Mode → live Tester & Exec subagents → Events & completion | 0s–12s + 60s–104s | 2.0× / 4.5× / 1.6× |

## T3-driven LangGraph orchestration demo (2026-12-25)

End-to-end CLI recording of `run-t3-demo-041727` (`mask_email` on `Test_Projects/greeting-kit`):
[`t3-langgraph-orchestration-demo.mp4`](./t3-langgraph-orchestration-demo.mp4) (3m 10s, 1440×900,
15 fps). Reproduce with `.\\.venv\\Scripts\\python.exe docs\\demo_t3_orchestration.py`.
