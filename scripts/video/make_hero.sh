#!/usr/bin/env bash
# make_hero.sh — turn a project video into a website hero (banner) loop.
#
# Usage:
#   scripts/video/make_hero.sh <outdir> <slug> <src> <in_sec> <out_sec> [speed=1.0] [ypos=0.5] [extra_vf]
#
# Produces in <outdir>/:
#   <slug>-hero.mp4    1600x800 (2:1) H.264, no audio, faststart, seamless crossfade loop, <= ~2.7 MB
#   <slug>-poster.jpg  1600x500 center band of frame 0 (upload as Banner.image; crop 0,0,1600,500)
#   <slug>-thumb.jpg   1000x600 (5:3) still for Project.gallery_image
#
#   speed   < 1 slows fast footage (0.5 = half speed); the loop gets longer accordingly
#   ypos    vertical crop position when cutting 2:1 from a taller frame (0 top, 0.5 center, 1 bottom)
#   extra   extra ffmpeg -vf filters applied after scaling, e.g. "minterpolate=fps=30:mi_mode=blend"
#           for low-frame-rate sources
#
# Example:
#   scripts/video/make_hero.sh ~/hero landmarklens LandmarkLens_UIST2026.mp4 156 167
#
# Pre-crop first (ffmpeg -vf crop=...) when the interesting region is not the full frame width,
# e.g. to drop an app's side panels. See docs/PROJECT_VIDEO_PLAYBOOK.md.
set -euo pipefail
outdir=$1 slug=$2 src=$3 in=$4 out=$5 speed=${6:-1.0} y=${7:-0.5} extra=${8:-}
mkdir -p "$outdir"; src=$(realpath "$src"); cd "$outdir"
pts=$(python3 -c "print(1/$speed)")
vf="crop=iw:iw/2:0:(ih-iw/2)*$y,scale=1600:800:flags=lanczos${extra:+,$extra},setpts=$pts*PTS,fps=30,format=yuv420p"
ffmpeg -v error -y -ss "$in" -to "$out" -i "$src" -an -vf "$vf" -c:v libx264 -crf 14 -preset medium "$slug-inter.mp4"
D=$(ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 "$slug-inter.mp4")
off=$(python3 -c "print(round($D-2,3))")
# Crossfade the first second over the last so the loop point is invisible.
ffmpeg -v error -y -i "$slug-inter.mp4" -filter_complex "[0:v]split[a][b];[a]trim=start=1,setpts=PTS-STARTPTS[main];[b]trim=end=1,setpts=PTS-STARTPTS[head];[main][head]xfade=transition=fade:duration=1:offset=$off[v]" -map "[v]" -an -c:v libx264 -crf 14 "$slug-loop.mp4"
for crf in 27 29 31; do
  ffmpeg -v error -y -i "$slug-loop.mp4" -an -c:v libx264 -profile:v high -level 4.0 -pix_fmt yuv420p -crf $crf -preset slow -g 60 -keyint_min 60 -sc_threshold 0 -movflags +faststart -map_metadata -1 "$slug-hero.mp4"
  [ "$(stat -c %s "$slug-hero.mp4")" -le 2700000 ] && break
done
ffmpeg -v error -y -i "$slug-hero.mp4" -vf "select=eq(n\,0),crop=1600:500:0:150" -frames:v 1 -q:v 3 "$slug-poster.jpg"
ffmpeg -v error -y -i "$slug-hero.mp4" -vf "select=eq(n\,0),crop=1333:800:133:0,scale=1000:600" -frames:v 1 -q:v 3 "$slug-thumb.jpg"
rm -f "$slug-inter.mp4" "$slug-loop.mp4"
printf "%s: crf=%s %sKB %ss\n" "$slug" "$crf" "$(( $(stat -c %s "$slug-hero.mp4")/1024 ))" "$(ffprobe -v error -show_entries format=duration -of default=nw=1:nk=1 "$slug-hero.mp4")"
