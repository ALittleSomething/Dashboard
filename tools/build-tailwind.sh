#!/bin/sh
# Regenerate dashboard/static/css/tailwind.css from tools/tailwind-input.css
# using the local Tailwind standalone CLI (no Node, no npm).
# The Dockerfile runs the same CLI command at image-build time, but
# with a binary downloaded from GitHub releases (the 43 MB binary
# cannot ride the snapshot push, so it is not vendored in the repo).
# Run from anywhere.
set -eu
cd "$(dirname "$0")/.."
./tools/tailwindcss -i tools/tailwind-input.css \
  -o dashboard/static/css/tailwind.css \
  --content "templates/**/*.html" --minify
echo "Built dashboard/static/css/tailwind.css"
