#!/usr/bin/env bash
# Optional launcher for panels that run a shell command.
# Installs dependencies, then starts Seris.
set -e
cd "$(dirname "$0")"
python3 -m pip install --user --disable-pip-version-check -q -r requirements.txt
exec python3 main.py
