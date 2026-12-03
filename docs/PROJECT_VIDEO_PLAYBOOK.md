# Project page + video playbook

How we publish a project page with a hero (header) video and an official YouTube video. Written
December 2026 after a batch of new pages; scripts are in `scripts/video/`.

## The rules

1. **Hero images and videos never contain text.** No titles, captions, slides, lower-thirds, logos,
   or text-heavy UI. The page already overlays the project name; text in the hero competes with it
   and gets cut mid-word by the crop. Show the system *doing* its thing.
2. **One video banner per project**, marked *favorite*. Other banners, if any, are images (every
   slide's video downloads at page load).
3. **Every video banner has a poster image** (`Banner.image`) and **alt text** (`Banner.alt_text`).
   The poster is what reduced-motion visitors and slow connections see; alt text is what screen
   readers announce (the video itself is `aria-hidden`).
4. **Small files.** Hero loops target ≤ 2.5 MB (hard cap 10 MB; `make_hero.sh` warns over the
   target and fails over the cap). Never upload a full-length video as a banner (the form refuses
   clips over 60 s). The server converts every upload (MP4, WebM or MOV, up to 250 MB) to an MP4 of
   at most 10 MB ([#1468](https://github.com/makeabilitylab/makeabilitylabwebsite/issues/1468)); a
   `make_hero.sh` loop already fits, so the server copies it without re-encoding.
5. **Every project page links an official YouTube video** (`Project.featured_video`). Prefer the lab
   channel ([@MakeabilityLab](https://www.youtube.com/@makeabilitylab)); if a video exists only on a
   student's personal channel, re-upload to the lab channel with the prologue. A conference
   channel upload (e.g. ACM SIGCHI) is fine to link when it is the only official version.
6. **The poster and gallery thumbnail show the payoff.** Pick the still where the system's effect
   is visible (e.g. for a translation app, the translated sign, not the original). Both stills are
   frame 0 of the loop; set `STILL_AT` so the loop starts on that moment (step 3).
7. **No identifiable study participants** in public footage unless releases cover web use.
8. **Unpublished work stays hidden** (`is_visible` off) until accepted. A hidden project's name
   must not appear anywhere public. Check member bios on the live site: they list a person's
   projects, and filtering out hidden ones is proposed in
   [#1469](https://github.com/makeabilitylab/makeabilitylabwebsite/pull/1469); if that has not
   merged, a hidden project's name shows there. Uploaded files are public under `/media/` even when
   the project is hidden (the gallery thumbnail keeps its filename), so give media for unpublished
   work a neutral filename, or upload it when the project goes public.

## How the hero renders (why the spec is what it is)

The hero is **500 px tall at every viewport width**, one MP4, `object-fit: cover`, centered (markup
in `website/templates/website/base.html`, sizing in `website/static/website/css/base.css`). So phones
see a narrow vertical slice from the middle and wide monitors see a thin horizontal band. A **2:1
master (1600×800)** is the best compromise. Keep the subject in the **center ~360×312 px** of the
master, and keep the lower-left calm and dark (the title sits there over a gradient).

Why 360 px wide: on a project page the video shows the center 576×312 at its tightest, but two
views are tighter. The poster (1600×500, what reduced-motion visitors see) is shown at 1:1, so a
360 px phone sees only its center 360 px. The landing page (`index.css`) shows the video at its
natural 1600 px width, so a banner also marked *landing page* shows only the center 360 px of the
master on a 360 px phone.

## Steps

### 1. Find the source video

Use the original export, not a YouTube re-download. Places to look: the PI's talk folders
(videos get copied there while building talks), the project's Slack channel, the student's
Drive, and the camera-ready supplement. Ask the first author if none is found.

Install tools once (no sudo needed): `uv tool install yt-dlp` and an ffmpeg build with libx264
(includes `ffprobe`; the contact-sheet commands need `drawtext`, i.e. libfreetype). The scripts
also use `bash` and `awk`. They are tested on Linux only; they avoid GNU-only tools, but macOS is
untested.

### 2. Pick the moment

Make a contact sheet and choose an 8–12 s segment that captures the essence of the project, with
no text on screen and gentle motion (at most ~1 cut every 1.5–3 s, nothing flashing):

```bash
ffmpeg -i src.mp4 -vf "fps=1/5,scale=320:-2,drawtext=text='%{pts\:hms}':x=5:y=5:fontsize=18:fontcolor=yellow,tile=8x5" sheet_%02d.jpg
```

Each sheet covers 200 s (40 tiles, one per 5 s), so a long video gives several sheets.

Then re-sheet the candidate range at 1 fps to pick exact in/out points.

### 3. Render the hero loop, poster, and gallery thumbnail

```bash
[STILL_AT=<sec>] scripts/video/make_hero.sh ~/hero <slug> src.mp4 <in_sec> <out_sec> [speed] [ypos] [extra_vf]
```

- Fast cuts or short clips: slow down (`speed` 0.5–0.85).
- App with side panels or toolbars: pre-crop to the canvas first (`ffmpeg -vf crop=W:H:X:Y`).
- Low-frame-rate sources (e.g. 2 fps scan tours): add `minterpolate=fps=30:mi_mode=blend`.
- Sources wider than 2:1 are cropped to 2:1 from the center; `ypos` applies only to taller ones.
- The loop is 1 s shorter than the cut (after `speed`); the first second crossfades over the end.
- **Choose the still (rule 6).** The poster and thumbnail are frame 0. Make a sheet of the first
  render (`ffmpeg -i <slug>-hero.mp4 -vf "fps=2,scale=320:-2,drawtext=text='%{pts\:hms}':x=5:y=5:fontsize=18:fontcolor=yellow,tile=6x4" hero_%02d.jpg`),
  find the payoff moment, and re-run with `STILL_AT=<seconds into the loop>` (plain seconds or
  the tile's stamp, e.g. `STILL_AT=0:00:04.500`). The loop is rotated to start there, so it stays
  seamless and the poster matches the first frame of playback. Pick a moment before the loop's
  last second: that second is the crossfade, so a still there blends two moments.
- Over 2.5 MB the script warns; over 10 MB it exits with an error. Shorten the cut or pick a
  calmer segment rather than uploading it.

Review every loop in a page that mimics the hero box (500 px tall, `object-fit: cover`, at ~1440 px
and 360 px widths), and look at the poster at 360 px too, before uploading.

### 4. Official YouTube video with prologue

The logo animation is in the lab Dropbox under `MakeabilityLabLogos/LogoAnimation/`.

```bash
LOGO=/path/to/MakeabilityLab_LogoAnimation_v1.mp4 \
  scripts/video/add_prologue.sh src.mp4 <Name>_<VENUE><YEAR>_MakeabilityLab.mp4
```

Upload to the lab channel: title `"<Name>: <paper subtitle>"`, description with the paper
citation, authors, and links to the project page and paper PDF; add captions (`.srt`) when
available. Then create a `Video` record on the site and set it as the project's featured video.

### 5. Site entry (`/admin`)

- **Project:** name, `short_name` (URL slug), start date, `summary` (one sentence),
  `about` (150–300 words, from the paper's abstract; mention awards), keywords and umbrellas
  (reuse existing ones), gallery image (`-thumb.jpg`, crop 0,0,1000,600) + alt text,
  `is_visible` **off** until reviewed.
- **Banner** (inline on the project form, or Banners → Add): video = `-hero.mp4`,
  image = `-poster.jpg` (crop 0,0,1600,500), alt text, *favorite* on, no title text needed.
- **Project roles:** everyone on the paper who belongs on the page, with start/end dates.
- **Publications:** open each paper and add the project under *Projects*.
- Check the live page at phone and desktop widths, then turn `is_visible` on.
