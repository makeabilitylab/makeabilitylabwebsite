#!/usr/bin/env bash
# make_hero.sh — turn a project video into a website hero (banner) loop.
#
# Usage:
#   [STILL_AT=<sec>] scripts/video/make_hero.sh <outdir> <slug> <src> <in_sec> <out_sec> [speed=1.0] [ypos=0.5] [extra_vf]
#
# Produces in <outdir>/:
#   <slug>-hero.mp4    1600x800 (2:1) H.264, no audio, faststart, seamless crossfade loop
#   <slug>-poster.jpg  1600x500 center band of frame 0 (upload as Banner.image; crop 0,0,1600,500)
#   <slug>-thumb.jpg   1000x600 (5:3) still of frame 0 for Project.gallery_image
#
#   speed     < 1 slows fast footage (0.5 = half speed); the loop gets longer accordingly
#   ypos      vertical crop position when cutting 2:1 from a taller frame (0 top, 0.5 center,
#             1 bottom); sources wider than 2:1 are cropped to 2:1 from the center instead
#   extra_vf  extra ffmpeg filters applied after scaling and slowing, e.g.
#             "minterpolate=fps=30:mi_mode=blend" for low-frame-rate sources
#   STILL_AT  seconds into the finished loop of the "payoff" moment (the system's effect is
#             visible). The loop is rotated so that moment is frame 0, which is what the poster
#             and thumbnail show and where playback starts. Rotating a seamless loop keeps it
#             seamless. Default 0 (no rotation). Plain seconds (4.5) or the H:MM:SS.mmm stamp
#             from a contact sheet (0:00:04.500). Pick a moment before the loop's last second:
#             that second is the crossfade, so a still there is a blend of two moments (warned).
#
# The loop is 1 s shorter than the cut (after speed): the first second is crossfaded over the
# end. The cut must give a loop of at least 2 s.
#
# Size (MB = 1,000,000 bytes): tries CRF 27, 29, 31 and keeps the first under the 2.5 MB target.
# Over the target at CRF 31: warns and exits 0. Over the 10 MB hard cap: exits 3 (files kept so you
# can inspect them; do not upload). Shorten the cut or use a calmer segment.
#
# Requires: ffmpeg/ffprobe with libx264, awk. Avoids GNU-only tools; tested on Linux only.
#
# Example:
#   STILL_AT=4.5 scripts/video/make_hero.sh ~/hero landmarklens LandmarkLens_UIST2026.mp4 156 167
#
# Pre-crop first (ffmpeg -vf crop=...) when the interesting region is not the full frame width,
# e.g. to drop an app's side panels. See docs/PROJECT_VIDEO_PLAYBOOK.md.
set -euo pipefail

# Prints the header's "Usage:" block (up to the next bare "#" line).
usage() { sed -n '/^# Usage:/,/^#$/p' "$0" | sed '$d; s/^# \{0,1\}//'; }
if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then usage; exit 0; fi
if [ $# -lt 5 ] || [ $# -gt 8 ]; then usage >&2; exit 2; fi

TARGET_BYTES=2500000   # 2.5 MB target
CAP_BYTES=10000000     # 10 MB hard cap (the most the site serves; #1468)

outdir=$1 slug=$2 src=$3 in=$4 out=$5 speed=${6:-1.0} y=${7:-0.5} extra=${8:-} still=${STILL_AT:-0}
# STILL_AT: non-negative seconds, optionally as [H:]M:SS(.mmm); anything else is an error.
case $still in
  ''|*[!0-9.:]*|.|*.*.*|*.*:*|:*|*:|*::*|*:.)
    echo "make_hero.sh: STILL_AT must be seconds into the loop, e.g. 4.5 or 0:00:04.5 (got '$still')" >&2; exit 2 ;;
esac
still=$(awk -v t="$still" 'BEGIN { n = split(t, p, ":"); s = 0; for (i = 1; i <= n; i++) s = s * 60 + p[i]; print s }')
[ -f "$src" ] || { echo "make_hero.sh: source not found: $src" >&2; exit 2; }
case $src in /*) ;; *) src=$PWD/$src ;; esac
mkdir -p "$outdir"; cd "$outdir"

size() { wc -c < "$1" | tr -d ' '; }
dur() { ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 "$1"; }
calc() { awk "BEGIN { print $1 }"; }
trap 'rm -f "$slug-inter.mp4" "$slug-loop.mp4" "$slug-rot.mp4"' EXIT

pts=$(calc "1/$speed")
# Largest 2:1 rectangle: full width for 2:1-or-taller frames (positioned by ypos), full height and
# centred for wider ones. setsar=1 keeps the output square-pixel when the source isn't exactly 2:1.
crop="crop='min(iw,2*ih)':'min(ih,iw/2)':(iw-ow)/2:(ih-oh)*$y"
vf="$crop,scale=1600:800:flags=lanczos,setsar=1,setpts=$pts*PTS${extra:+,$extra},fps=30,format=yuv420p"
ffmpeg -v error -y -ss "$in" -to "$out" -i "$src" -an -vf "$vf" -c:v libx264 -crf 14 -preset medium "$slug-inter.mp4"
D=$(dur "$slug-inter.mp4")
if [ "$(calc "($D < 3) ? 1 : 0")" = 1 ]; then
  echo "make_hero.sh: cut is ${D}s after speed; need >= 3 s (the loop is 1 s shorter)" >&2; exit 2
fi
off=$(calc "$D - 2")
# Crossfade the first second over the last so the loop point is invisible.
ffmpeg -v error -y -i "$slug-inter.mp4" -filter_complex "[0:v]split[a][b];[a]trim=start=1,setpts=PTS-STARTPTS[main];[b]trim=end=1,setpts=PTS-STARTPTS[head];[main][head]xfade=transition=fade:duration=1:offset=$off[v]" -map "[v]" -an -c:v libx264 -crf 14 "$slug-loop.mp4"
loop=$slug-loop.mp4
if [ "$(calc "($still > 0) ? 1 : 0")" = 1 ]; then
  L=$(dur "$loop")
  if [ "$(calc "($still >= $L) ? 1 : 0")" = 1 ]; then
    echo "make_hero.sh: STILL_AT=$still is past the end of the ${L}s loop" >&2; exit 2
  fi
  if [ "$(calc "($still > $L - 1) ? 1 : 0")" = 1 ]; then
    echo "make_hero.sh: WARNING STILL_AT=$still is in the last second (the crossfade), so the poster blends two moments; pick an earlier time" >&2
  fi
  # Rotate: [still, end) then [0, still). Both joins are seamless (end->0 is the crossfade).
  ffmpeg -v error -y -i "$loop" -filter_complex "[0:v]split[a][b];[a]trim=start=$still,setpts=PTS-STARTPTS[tail];[b]trim=end=$still,setpts=PTS-STARTPTS[head];[tail][head]concat=n=2:v=1:a=0[v]" -map "[v]" -an -c:v libx264 -crf 14 "$slug-rot.mp4"
  loop=$slug-rot.mp4
fi
for crf in 27 29 31; do
  ffmpeg -v error -y -i "$loop" -an -c:v libx264 -profile:v high -level 4.0 -pix_fmt yuv420p -crf $crf -preset slow -g 60 -keyint_min 60 -sc_threshold 0 -movflags +faststart -map_metadata -1 "$slug-hero.mp4"
  [ "$(size "$slug-hero.mp4")" -le $TARGET_BYTES ] && break
done
# Stills: convert the BT.709 video matrix to the BT.601 full range that browsers assume for JPEG,
# so the poster's colours match the video that replaces it.
jpg="scale=in_color_matrix=bt709:out_color_matrix=bt601:out_range=pc,format=yuvj420p"
ffmpeg -v error -y -i "$slug-hero.mp4" -vf "select=eq(n\,0),crop=1600:500:0:150,$jpg" -frames:v 1 -q:v 3 "$slug-poster.jpg"
ffmpeg -v error -y -i "$slug-hero.mp4" -vf "select=eq(n\,0),crop=1333:800:133:0,scale=1000:600,$jpg" -frames:v 1 -q:v 3 "$slug-thumb.jpg"
bytes=$(size "$slug-hero.mp4")
printf "%s: crf=%s %sKB %ss\n" "$slug" "$crf" "$((bytes / 1024))" "$(dur "$slug-hero.mp4")"
if [ "$bytes" -gt $CAP_BYTES ]; then
  echo "make_hero.sh: ERROR $bytes bytes is over the 10 MB hard cap; do not upload. Shorten the cut or pick a calmer segment." >&2; exit 3
elif [ "$bytes" -gt $TARGET_BYTES ]; then
  echo "make_hero.sh: WARNING $bytes bytes is over the 2.5 MB target (under the 10 MB cap). Consider a shorter or calmer cut." >&2
fi
