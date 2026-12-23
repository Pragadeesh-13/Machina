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
