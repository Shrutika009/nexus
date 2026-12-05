#!/usr/bin/env sh
# Turn the end-to-end test's step screenshots into docs/demo.gif.
#
#   cd frontend && DEMO=1 npm run e2e -- --grep upload   # writes e2e/demo-frames/NN.png
#   sh scripts/demo-gif.sh                              # needs ffmpeg
#
# Each frame is shown for 2 seconds; a two-pass palette keeps the GIF small and sharp.
set -eu
frames="frontend/e2e/demo-frames"
out="docs/demo.gif"
[ -d "$frames" ] || { echo "no $frames: run the e2e test with DEMO=1 first" >&2; exit 1; }

filters="scale=1024:-1:flags=lanczos"
ffmpeg -y -loglevel error -framerate 0.5 -i "$frames/%02d.png" \
  -vf "$filters,palettegen=stats_mode=diff" /tmp/nexus-palette.png
ffmpeg -y -loglevel error -framerate 0.5 -i "$frames/%02d.png" -i /tmp/nexus-palette.png \
  -lavfi "$filters [x]; [x][1:v] paletteuse=dither=bayer:bayer_scale=5" -loop 0 "$out"
echo "wrote $out ($(wc -c < "$out") bytes)"
