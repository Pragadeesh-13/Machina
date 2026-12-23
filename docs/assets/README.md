# Demo GIFs

These GIFs are real Machina TUI captures extracted from the raw screen
recordings in `.machina/recordings/` (runtime artifacts are gitignored):

| GIF | Raw video source | Clip | Speed | Output |
| :--- | :--- | :--- | :---: | :--- |
| [`machina-planning-review.gif`](./machina-planning-review.gif) | `machina-normal-run-farewell-2026-12-23.mp4` (21m 04s) | 240s → 360s | 8× | 15s, 900px wide |
| [`machina-zero-command-plan.gif`](./machina-zero-command-plan.gif) | `machina-zero-command-setup-run-2026-12-23.mp4` (46m 59s) | 600s → 780s | 10× | 18s, 800px wide |
| [`machina-zero-command-complete.gif`](./machina-zero-command-complete.gif) | `machina-zero-command-setup-run-2026-12-23.mp4` (46m 59s) | 2600s → 2818s | 12× | 18.2s, 680px wide |

No UI elements were staged or mocked. Each GIF was resized, palette-optimized,
and sped up with FFmpeg (`setpts=PTS/<speed>`, `fps`, `palettegen/paletteuse`)
from the raw recording.
