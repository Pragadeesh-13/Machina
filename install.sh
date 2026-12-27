#!/usr/bin/env bash
set -euo pipefail

printf "\n  MACHINA — Installing CLI...\n\n"

# 1. Ensure `uv` is installed (manages Python + isolated tool env automatically — no manual venv!)
if ! command -v uv >/dev/null 2>&1; then
  printf "Installing uv...\n"
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
fi

# 2. Install ffmpeg if missing (used for optional PR demo video recording)
if ! command -v ffmpeg >/dev/null 2>&1; then
  if command -v brew >/dev/null 2>&1; then
    printf "Installing ffmpeg via Homebrew...\n"
    brew install ffmpeg || true
  elif command -v apt-get >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    printf "Installing ffmpeg via apt...\n"
    sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg || true
  fi
fi

# 3. Install Machina globally in an isolated tool environment on PATH
printf "Installing Machina...\n"
uv tool install --force --python ">=3.11" --from "git+https://github.com/Pragadeesh-13/Machina.git" machina
uv tool update-shell >/dev/null 2>&1 || true

# 3b. Verify strict native Sixel preview dependencies (no half-block fallback)
TOOL_PY="$HOME/.local/share/uv/tools/machina/bin/python"
if [ -x "$TOOL_PY" ]; then
  printf "Verifying Sixel preview dependencies (Pillow, textual-image)...\n"
  "$TOOL_PY" -c "import PIL; from textual_image.widget import SixelImage" || {
    printf "ERROR: Missing required Sixel dependency (Pillow / textual-image). Half-block fallback is disabled.\n" >&2
    exit 1
  }
fi

# 4. Install Playwright Chromium browser for PR demo video recording (best-effort)
printf "Installing Playwright Chromium browser...\n"
if [ -x "$TOOL_PY" ]; then
  "$TOOL_PY" -m playwright install chromium >/dev/null 2>&1 || true
fi

printf "\n✓ Machina installed!\n"
printf "  Run 'machina' inside any Git repository to start.\n\n"
