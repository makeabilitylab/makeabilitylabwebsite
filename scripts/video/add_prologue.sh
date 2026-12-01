#!/usr/bin/env bash
# add_prologue.sh — prepend the Makeability Lab logo animation ("prologue") to a project
# video before uploading it to the lab YouTube channel.
#
# Usage:
#   LOGO=/path/to/MakeabilityLab_LogoAnimation_v1.mp4 scripts/video/add_prologue.sh <src.mp4> <out.mp4>
#
# The logo animation (5 s, 1920x1080, silent) is in the lab Dropbox under
# MakeabilityLabLogos/LogoAnimation/. The output matches the source's frame rate (no judder),
# is 1920x1080 H.264 CRF 18 + AAC 192k, with silence under the logo.
#
# Frame rate: the stream's nominal rate (r_frame_rate) when it is 60 fps or less, so 24000/1001
# etc. stay exact. Some variable-frame-rate files (screen recorders, phones) report a timebase
# such as 1000/1 there instead; those use the average rate rounded, capped at 60.
#
# Requires: ffmpeg/ffprobe with libx264, awk.
#
# Example:
#   LOGO=/path/to/MakeabilityLab_LogoAnimation_v1.mp4 \
#     scripts/video/add_prologue.sh LandmarkLens_UIST2026.mp4 LandmarkLens_UIST2026_MakeabilityLab.mp4
set -euo pipefail

# Prints the header's "Usage:" block (up to the next bare "#" line).
usage() { sed -n '/^# Usage:/,/^#$/p' "$0" | sed '$d; s/^# \{0,1\}//'; }
if [ "${1:-}" = "-h" ] || [ "${1:-}" = "--help" ]; then usage; exit 0; fi
if [ $# -ne 2 ]; then usage >&2; exit 2; fi
: "${LOGO:?Set LOGO to the path of MakeabilityLab_LogoAnimation_v1.mp4}"
src=$1 out=$2
probe() { ffprobe -v error "$@"; }
rate() { probe -select_streams v:0 -show_entries "stream=$1" -of default=nw=1:nk=1 "$src"; }
r=$(rate r_frame_rate) avg=$(rate avg_frame_rate)
fps=$(awk -v r="$r" -v a="$avg" 'BEGIN {
  split(r, p, "/"); rv = (p[2] > 0) ? p[1] / p[2] : 0
  split(a, q, "/"); av = (q[2] > 0) ? q[1] / q[2] : 0
  if (rv > 0 && rv <= 60) print r
  else if (av > 0) { f = int(av + 0.5); print (f > 60 ? 60 : f) }
  else print 30
}')
[ "$fps" = "$r" ] || echo "add_prologue.sh: source reports r_frame_rate=$r (avg $avg); using $fps fps" >&2
logo_dur=$(probe -show_entries format=duration -of default=nw=1:nk=1 "$LOGO")
src_dur=$(probe -show_entries format=duration -of default=nw=1:nk=1 "$src")
if [ -n "$(probe -select_streams a -show_entries stream=index -of csv=p=0 "$src" | head -1)" ]; then
  a1="[1:a]aresample=48000,aformat=channel_layouts=stereo[a1]"
else
  a1="anullsrc=r=48000:cl=stereo,atrim=duration=$src_dur[a1]"
fi
ffmpeg -v error -y -i "$LOGO" -i "$src" -f lavfi -t "$logo_dur" -i anullsrc=r=48000:cl=stereo -filter_complex "\
[0:v]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2:color=white,fps=$fps,format=yuv420p,setsar=1[v0];\
[1:v]scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2,fps=$fps,format=yuv420p,setsar=1[v1];\
[2:a]anull[a0];$a1;[v0][a0][v1][a1]concat=n=2:v=1:a=1[v][a]" \
  -map "[v]" -map "[a]" -c:v libx264 -crf 18 -preset slow -c:a aac -b:a 192k -movflags +faststart "$out"
echo "$out: $(( $(wc -c < "$out" | tr -d ' ') / 1048576 )) MB"
