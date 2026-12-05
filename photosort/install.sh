#!/usr/bin/env bash
# PhotoSort installer for macOS (Apple Silicon or Intel).
# Installs exiftool + Python via Homebrew, then PhotoSort into ~/PhotoSort/venv.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
HOME_DIR="${PHOTOSORT_HOME:-$HOME/PhotoSort}"
VENV="$HOME_DIR/venv"

if ! command -v brew >/dev/null 2>&1; then
  echo "Homebrew is needed first. Install it from https://brew.sh and run this script again."
  exit 1
fi

echo "==> Installing exiftool and Python (Homebrew)"
brew list exiftool >/dev/null 2>&1 || brew install exiftool
brew list python@3.12 >/dev/null 2>&1 || brew install python@3.12
PY="$(brew --prefix python@3.12)/bin/python3.12"

echo "==> Creating $VENV"
mkdir -p "$HOME_DIR"
[ -x "$VENV/bin/python" ] || "$PY" -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip >/dev/null

EXTRAS="raw"
if [ "${1:-}" != "--no-ai" ]; then
  EXTRAS="raw,ai"
  echo "==> Installing PhotoSort with the AI models' runtime (PyTorch, ~1 GB)"
else
  echo "==> Installing PhotoSort (no AI)"
fi
"$VENV/bin/pip" install -e "$HERE[$EXTRAS]"

LINE="alias photosort='$VENV/bin/photosort'"
if [ -f "$HOME/.zshrc" ] && grep -qF "$LINE" "$HOME/.zshrc"; then
  :
else
  echo "$LINE" >> "$HOME/.zshrc"
  echo "==> Added the 'photosort' command to ~/.zshrc"
fi

echo
echo "Done. Open a new Terminal window, then for example:"
echo "  photosort run '/Volumes/My Drive/Photos'"
echo "  photosort review"
