#!/usr/bin/env bash
# Sets up the Python that stitch's cleanup pass runs on: a private venv with numpy and mlx-whisper.
# It writes only:  $STITCH_VENV if you set it, else ~/.local/share/stitch/venv/   (delete that folder to undo it)
# Apple Silicon Macs only (mlx-whisper runs on Apple's MLX). The stitch itself needs none of this, only ffmpeg.
# The whisper model (~1.6 GB) downloads the first time cleanup runs, into the Hugging Face cache (~/.cache/huggingface).
# --force rebuilds the venv, but only one this script made (it leaves a marker file inside); it never deletes
# any other folder.
set -euo pipefail
VENV="${STITCH_VENV:-$HOME/.local/share/stitch/venv}"
VENV="${VENV%/}"
MARK=".made-by-stitch-setup-cleanup"

if [[ "$(uname -s)" != "Darwin" || "$(uname -m)" != "arm64" ]]; then
  echo "The cleanup pass needs an Apple Silicon Mac (mlx-whisper). The stitch itself works without it."
  exit 1
fi

# mlx publishes wheels for recent Pythons only: take the newest of these that is installed
PY="${PYTHON:-}"
if [[ -z "$PY" ]]; then
  for v in 3.13 3.12 3.11 3.10; do
    if command -v "python$v" >/dev/null 2>&1; then PY="python$v"; break; fi
  done
fi
if [[ -z "$PY" ]]; then
  echo "No python3.10 to python3.13 found. Install one (brew install python@3.13), or set PYTHON=/path/to/python."
  exit 1
fi

if [[ -e "$VENV" ]]; then
  if [[ "${1:-}" != "--force" ]]; then
    echo "$VENV already exists. Re-run with --force to rebuild it."
    exit 1
  fi
  if [[ ! -f "$VENV/$MARK" || ! -f "$VENV/pyvenv.cfg" || -L "$VENV" ]]; then
    echo "$VENV wasn't made by this script, so it was left alone. Point STITCH_VENV at a new folder,"
    echo "or remove that folder yourself if you're sure."
    exit 1
  fi
  rm -rf "$VENV"
fi
"$PY" -m venv "$VENV"
touch "$VENV/$MARK"
"$VENV/bin/python" -m pip install --upgrade pip >/dev/null
"$VENV/bin/python" -m pip install numpy mlx-whisper
"$VENV/bin/python" -c "import numpy, mlx_whisper; print('cleanup is ready:', '$VENV/bin/python')"
