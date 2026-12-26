# Demo GIFs

Real `1280×720` Playwright captures of the live Machina Textual TUI served via `textual-serve`
and driven with [`src/machina/demo_effects.py`](../../src/machina/demo_effects.py) (`CinematicPointer`
cubic-eased cursor, click ripples, and smooth zoom in/out), resized to `1024px` wide and
palette-optimized with FFmpeg (`fps=14`, two-pass `palettegen/paletteuse`) with zero startup
dead air; no mocked UI.

## Interactive TUI Demo GIFs (2026-12-27)

Captured against live Machina runs in `D:\Machina` (including merged self-hosted PR `#47`,
`Add read-only Ask mode`):

| GIF | Stage |
| :--- | :--- |
| [`machina-run-request-planning.gif`](./machina-run-request-planning.gif) | New Run screen → read-only `Ask` mode (`read-only · Esc to cancel`) → `Feature` request entry |
| [`machina-run-plan-review.gif`](./machina-run-plan-review.gif) | Completed run → `Stories & ACs` (verified Given/When/Then proofs) & `DoR & DoD` Docker gates |
| [`machina-run-executor-verification.gif`](./machina-run-executor-verification.gif) | Parallel Tester & Exec orchestrators, Task DAG, Beyonder/Exec conversation & PostgreSQL `Events` audit trail |
| [`machina-run-complete-summary.gif`](./machina-run-complete-summary.gif) | Integration `Diff`, acceptance-criteria traceability `Report`, and shipped GitHub `PR` tab |
| [`machina-fast-mode.gif`](./machina-fast-mode.gif) | Toggle `⚡ Fast` (`Fast Mode ON — planning disabled, 1 anti-slop pass.`) → Fast burst request entry |

## T3-driven LangGraph orchestration demo (2026-12-25)

End-to-end CLI recording of `run-t3-demo-041727` (`mask_email` on `Test_Projects/greeting-kit`):
[`t3-langgraph-orchestration-demo.mp4`](./t3-langgraph-orchestration-demo.mp4) (3m 10s, 1440×900,
15 fps). Reproduce with `.\\.venv\\Scripts\\python.exe docs\\demo_t3_orchestration.py`.
