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
4. **Small files.** Hero loops target ≤ 2.5 MB (hard cap 4 MB). Never upload a `.mov` or a
   full-length video as a banner. (Server-side enforcement is tracked in
   [#1468](https://github.com/makeabilitylab/makeabilitylabwebsite/issues/1468).)
5. **Every project page links an official YouTube video** (`Project.featured_video`). Prefer the lab
   channel ([@MakeabilityLab](https://www.youtube.com/@makeabilitylab)); if a video exists only on a
   student's personal channel, re-upload to the lab channel with the prologue. A conference
   channel upload (e.g. ACM SIGCHI) is fine to link when it is the only official version.
6. **No identifiable study participants** in public footage unless releases cover web use.
7. **Unpublished work stays hidden** (`is_visible` off) until accepted. Note: hidden project names
   must not leak elsewhere (member bios filter them out as of
   [#1469](https://github.com/makeabilitylab/makeabilitylabwebsite/pull/1469)).

## How the hero renders (why the spec is what it is)

The hero is **500 px tall at every viewport width**, one MP4, `object-fit: cover`, centered
(`website/templates/website/base.html`). So phones see a narrow vertical slice from the middle and
wide monitors see a thin horizontal band. A **2:1 master (1600×800)** is the best compromise. Keep the
subject in the center ~576×312 px of the master (visible on every screen), and keep the lower-left
calm and dark (the title sits there over a gradient).

## Steps

### 1. Find the source video

Use the original export, not a YouTube re-download. Places to look: Jon's `Dropbox/Talks/<talk>/`
folders (videos get copied there while building talks), the project's Slack channel, the student's
Drive, and the camera-ready supplement. Ask the first author if none is found.

Install tools once (no sudo needed): `uv tool install yt-dlp` and an ffmpeg build with libx264.

### 2. Pick the moment

Make a contact sheet and choose an 8–12 s segment that captures the essence of the project, with
no text on screen and gentle motion (at most ~1 cut every 1.5–3 s, nothing flashing):

```bash
ffmpeg -i src.mp4 -vf "fps=1/5,scale=320:-2,drawtext=text='%{pts\:hms}':x=5:y=5:fontsize=18:fontcolor=yellow,tile=8x5" -frames:v 1 sheet.jpg
```

Then re-sheet the candidate range at 1 fps to pick exact in/out points.

### 3. Render the hero loop, poster, and gallery thumbnail

```bash
scripts/video/make_hero.sh ~/hero <slug> src.mp4 <in_sec> <out_sec> [speed] [ypos] [extra_vf]
```

- Fast cuts or short clips: slow down (`speed` 0.5–0.85).
- App with side panels or toolbars: pre-crop to the canvas first (`ffmpeg -vf crop=W:H:X:Y`).
- Low-frame-rate sources (e.g. 2 fps scan tours): add `minterpolate=fps=30:mi_mode=blend`.

Review every loop in a page that mimics the hero box (500 px tall, `object-fit: cover`, at ~1440 px
and 390 px widths) before uploading.

### 4. Official YouTube video with prologue

```bash
LOGO=~/Dropbox/MakeabilityLabLogos/LogoAnimation/MakeabilityLab_LogoAnimation_v1.mp4 \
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
