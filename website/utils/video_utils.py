"""
ffprobe / ffmpeg helpers for banner videos (#1468).

An editor may upload a large banner video (up to :data:`MAX_UPLOAD_BYTES` and
:data:`MAX_DURATION_SECONDS`). The server keeps that upload as the *original*
and serves a web-ready MP4 of at most :data:`MAX_SERVED_BYTES` made from it.
This module is the media layer of that pipeline; it knows nothing about Django
models. ``website.utils.banner_video_jobs`` runs it in the background, and
``BannerAdminForm`` uses :func:`probe` and :func:`check_upload` to refuse bad
uploads before anything is stored.

Pipeline, in short:

1. :func:`demuxer_for_header` picks the demuxer from the file's signature
   (``mov`` for ISO-BMFF, ``matroska`` for WebM). ffmpeg is never left to
   auto-detect: a text playlist renamed ``.mp4`` would otherwise be opened by
   the HLS demuxer, which follows the URLs inside it.
2. :func:`probe` runs ffprobe and returns a :class:`VideoInfo`. A file counts as
   a video only if it has a real video stream; ffprobe exits 0 on a valid MP4
   header followed by garbage.
3. :func:`check_upload` refuses what the hero can't use: over 60 s, a frame
   over 4096 px, portrait, or PQ (HDR10). HLG HDR (the iPhone default) is
   tone-mapped to SDR instead.
4. :func:`convert` stream-copies a file that is already small, H.264 and
   ``yuv420p``, which still strips audio and metadata such as a recorded
   location; anything else gets one ``libx264`` encode with a bitrate ceiling
   that follows the clip's length, plus one retry at three quarters of it if
   the result is over 10 MB.

Every command is an argv list (no shell), reads only local files
(``-protocol_whitelist file``) and runs under ``timeout`` and ``nice``, so a
hung ffmpeg ends itself even if the worker that started it is killed.

Example::

    from website.utils import video_utils

    demuxer = video_utils.demuxer_for_header(open(src, "rb").read(64))
    info = video_utils.probe(src, demuxer)
    video_utils.check_upload(info)          # raises VideoRejected
    result = video_utils.convert(src, dst, demuxer, info, os.path.getsize(src))
    result.size                             # <= MAX_SERVED_BYTES
"""

import json
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from fractions import Fraction

_logger = logging.getLogger(__name__)

# --- Limits ---------------------------------------------------------------
# Sizes are decimal (10 MB = 10,000,000 bytes), matching what editors see.

#: Largest upload accepted. The upload must arrive inside Gunicorn's 120 s
#: worker timeout, which at 250 MB needs about 17 Mbit/s.
MAX_UPLOAD_BYTES = 250_000_000
#: Largest file ever served as ``Banner.video``.
MAX_SERVED_BYTES = 10_000_000
#: Longest clip accepted.
MAX_DURATION_SECONDS = 60
#: Slack on that limit: containers report a little more than the frames span
#: (a real 60 s clip at 29.97 fps probes as 60.027 s).
DURATION_TOLERANCE_SECONDS = 0.5
#: Largest frame side accepted (4K DCI is 4096 wide).
MAX_FRAME_SIDE = 4096
#: The encode fits the frame inside this box and never enlarges or crops.
OUTPUT_MAX_WIDTH = 1600
OUTPUT_MAX_HEIGHT = 900
#: Frame rate cap; lower source rates are kept (forcing 30 on 24 fps judders).
MAX_OUTPUT_FPS = 30
#: A stream copy is allowed only up to this frame size.
COPY_MAX_WIDTH = 1920
COPY_MAX_HEIGHT = 1080
#: Bitrate ceiling: min(MAXRATE_CAP_KBPS, MAXRATE_BUDGET_KBITS / duration).
#: An 8 s loop tops out near the playbook's 2.5 MB; 29 s and longer near 9 MB.
MAXRATE_CAP_KBPS = 2500
MAXRATE_BUDGET_KBITS = 72_000
#: The one retry runs at this fraction of the first ceiling.
RETRY_FACTOR = 0.75
#: Wall-clock limit for one ffmpeg run, enforced by coreutils ``timeout``.
FFMPEG_TIMEOUT_SECONDS = 300
#: If ffmpeg ignores SIGTERM at the limit, ``timeout -k`` SIGKILLs it this
#: much later, so it can't outlive its parent.
FFMPEG_KILL_AFTER_SECONDS = 10
#: Lines of ffmpeg's stderr kept in the log when a run fails.
STDERR_TAIL_LINES = 5
#: Limit for one ffprobe run (it takes about 0.1 s, even on 184 MB).
PROBE_TIMEOUT_SECONDS = 30
#: A job started longer ago than this is shown as interrupted. Jobs queue on a
#: lock, so this leaves room for several ``FFMPEG_TIMEOUT_SECONDS`` runs.
STALE_JOB_MINUTES = 30

# color_transfer values ffprobe reports for the two HDR families.
HLG_TRANSFER = "arib-std-b67"
PQ_TRANSFER = "smpte2084"

# HLG -> SDR (BT.709) tone mapping, applied after the downscale so it runs on
# fewer pixels.
_HLG_TONEMAP = ("zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")


class VideoRejected(Exception):
    """The upload can't be used. The message is shown to the editor."""


class ConversionError(Exception):
    """ffmpeg failed, timed out, or could not get the file under the cap."""


@dataclass(frozen=True)
class VideoInfo:
    """What :func:`probe` learned about a file's first video stream.

    ``width`` and ``height`` are as stored, before ``rotation`` (degrees, from
    the display-matrix side data) is applied; use :func:`display_size`.
    ``duration`` is in seconds, or None when unknown.
    """
    width: int
    height: int
    rotation: int
    duration: float | None
    codec: str
    pix_fmt: str | None
    r_frame_rate: str | None
    avg_frame_rate: str | None
    color_transfer: str | None


@dataclass(frozen=True)
class ConversionResult:
    """Outcome of :func:`convert`: ``mode`` is ``"copy"`` or ``"encode"``."""
    mode: str
    size: int
    maxrate_kbps: int | None
    attempts: int


# --- Availability ----------------------------------------------------------


def ffmpeg_available():
    """True if both ``ffmpeg`` and ``ffprobe`` are on PATH.

    In local dev the mounted checkout can be ahead of the image, and an image
    can be built without them, so the code must work without them: see ``BannerAdminForm.clean_video``.
    """
    return bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


# --- Probing ---------------------------------------------------------------


def demuxer_for_header(header):
    """ffmpeg demuxer name for a file's first bytes, or None if unrecognized."""
    if header[4:8] == b"ftyp":
        return "mov"        # ISO base media: mp4, mov, m4v
    if header.startswith(b"\x1aE\xdf\xa3"):
        return "matroska"   # EBML: webm / mkv
    return None


def build_probe_command(path, demuxer):
    """The ffprobe argv for ``path``, with the demuxer forced."""
    return ["ffprobe", "-v", "error", "-protocol_whitelist", "file",
            "-f", demuxer, "-print_format", "json",
            "-show_format", "-show_streams", path]


def _float_or_none(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _rotation(stream):
    """Rotation in degrees from side data (or the legacy ``rotate`` tag)."""
    for side_data in stream.get("side_data_list") or []:
        if "rotation" in side_data:
            try:
                return int(round(float(side_data["rotation"])))
            except (TypeError, ValueError):
                return 0
    try:
        return int((stream.get("tags") or {}).get("rotate", 0))
    except (TypeError, ValueError):
        return 0


def parse_probe(data):
    """Build a :class:`VideoInfo` from ffprobe's JSON.

    Raises :class:`VideoRejected` when there is no real video stream (cover art
    doesn't count) or it has no frame size.
    """
    streams = data.get("streams") or []
    video = next(
        (s for s in streams
         if s.get("codec_type") == "video"
         and not (s.get("disposition") or {}).get("attached_pic")),
        None)
    if video is None:
        raise VideoRejected("This file has no video track.")
    width, height = video.get("width"), video.get("height")
    if not width or not height:
        raise VideoRejected("This file's video track has no frame size.")
    duration = (_float_or_none((data.get("format") or {}).get("duration"))
                or _float_or_none(video.get("duration")))
    return VideoInfo(
        width=int(width), height=int(height), rotation=_rotation(video),
        duration=duration, codec=video.get("codec_name") or "",
        pix_fmt=video.get("pix_fmt"), r_frame_rate=video.get("r_frame_rate"),
        avg_frame_rate=video.get("avg_frame_rate"),
        color_transfer=video.get("color_transfer"),
    )


def probe(path, demuxer):
    """Run ffprobe on ``path`` and return its :class:`VideoInfo`.

    Raises :class:`VideoRejected` if ffprobe fails, times out, prints something
    that isn't JSON, or finds no video stream.
    """
    unreadable = "This file couldn't be read as a video."
    try:
        completed = subprocess.run(
            build_probe_command(path, demuxer), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=PROBE_TIMEOUT_SECONDS)
    except (subprocess.TimeoutExpired, OSError):
        raise VideoRejected(unreadable)
    if completed.returncode != 0:
        raise VideoRejected(unreadable)
    try:
        data = json.loads(completed.stdout or b"")
    except ValueError:
        raise VideoRejected(unreadable)
    return parse_probe(data)


# --- Checks ------------------------------------------------------------------


def display_size(info):
    """(width, height) as shown, after a 90 or 270 degree rotation."""
    if abs(info.rotation) % 180 == 90:
        return info.height, info.width
    return info.width, info.height


def is_portrait(info):
    """True if the clip is taller than wide once its rotation is applied."""
    width, height = display_size(info)
    return height > width


def is_hlg(info):
    """True for HLG HDR (the iPhone default), which gets tone-mapped."""
    return info.color_transfer == HLG_TRANSFER


def check_upload(info):
    """Raise :class:`VideoRejected` if the hero can't use this clip."""
    if info.duration is None:
        raise VideoRejected("Couldn't read how long this clip is.")
    if info.duration > MAX_DURATION_SECONDS + DURATION_TOLERANCE_SECONDS:
        raise VideoRejected(
            f"This clip is {info.duration:.1f} seconds long; banner videos can be "
            f"at most {MAX_DURATION_SECONDS} seconds. Trim it and upload it again.")
    if max(info.width, info.height) > MAX_FRAME_SIDE:
        raise VideoRejected(
            f"This clip's frame is {info.width}×{info.height}; the most either side "
            f"can be is {MAX_FRAME_SIDE} pixels.")
    if is_portrait(info):
        raise VideoRejected(
            "This clip is portrait (taller than wide), which can't fill the wide "
            "banner without being heavily enlarged. Please upload a landscape clip.")
    if info.color_transfer == PQ_TRANSFER:
        raise VideoRejected(
            "This clip is HDR10 (PQ), which the server can't convert. Export it as "
            "SDR (or as HLG HDR) and upload it again.")


def can_stream_copy(info, size_bytes):
    """True if the file can be served as is, after stripping audio and metadata."""
    width, height = display_size(info)
    return (info.codec == "h264"
            and info.pix_fmt == "yuv420p"
            and not is_hlg(info)
            and width <= COPY_MAX_WIDTH and height <= COPY_MAX_HEIGHT
            and size_bytes <= MAX_SERVED_BYTES)


# --- Encoder settings ------------------------------------------------------


def bitrate_ceiling_kbps(duration):
    """The ``-maxrate`` in kbit/s: min(2500, 72000 / duration)."""
    return int(min(MAXRATE_CAP_KBPS, MAXRATE_BUDGET_KBITS / max(duration, 1)))


def _fraction(text):
    try:
        value = Fraction(text)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return value if value > 0 else None


def output_frame_rate(r_frame_rate, avg_frame_rate):
    """The ``fps`` filter value, as a string.

    Same rule as ``make_hero.sh``: use ``r_frame_rate`` when it is 60 or less,
    otherwise the rounded ``avg_frame_rate`` (variable-rate phone clips report a
    meaningless ``r_frame_rate``); then cap at :data:`MAX_OUTPUT_FPS`.

    >>> output_frame_rate("30000/1001", "30000/1001")
    '30000/1001'
    >>> output_frame_rate("90000/1", "2997/100")
    '30'
    """
    rate = _fraction(r_frame_rate)
    if rate is None or rate > 60:
        avg = _fraction(avg_frame_rate)
        rate = Fraction(round(avg)) if avg is not None and round(avg) > 0 else None
    if rate is None or rate > MAX_OUTPUT_FPS:
        rate = Fraction(MAX_OUTPUT_FPS)
    return str(rate)


def _ffmpeg_prefix(src, demuxer):
    return ["timeout", "-k", str(FFMPEG_KILL_AFTER_SECONDS), str(FFMPEG_TIMEOUT_SECONDS),
            "nice", "-n", "10",
            "ffmpeg", "-v", "error", "-y", "-protocol_whitelist", "file",
            "-f", demuxer, "-i", src]


_OUTPUT_FLAGS = ["-movflags", "+faststart", "-map_metadata", "-1", "-map_chapters", "-1"]


def build_copy_command(src, dst, demuxer):
    """Stream copy: first video stream only, no audio, no metadata, faststart.

    ``0:V:0`` (capital V) skips attached pictures, the same rule as
    :func:`parse_probe`; ``0:v:0`` can select cover art stored ahead of the
    video.
    """
    return [*_ffmpeg_prefix(src, demuxer),
            "-map", "0:V:0", "-an", "-sn", "-dn", "-c", "copy",
            *_OUTPUT_FLAGS, dst]


def build_encode_command(src, dst, demuxer, info, maxrate_kbps):
    """One ``libx264`` pass: fit inside 1600×900, cap at 30 fps, CRF 27 with a
    bitrate ceiling, ``yuv420p``, no audio, no metadata, faststart."""
    filters = [
        f"scale=w='min({OUTPUT_MAX_WIDTH},iw)':h='min({OUTPUT_MAX_HEIGHT},ih)'"
        ":force_original_aspect_ratio=decrease:force_divisible_by=2",
    ]
    if is_hlg(info):
        filters.append(_HLG_TONEMAP)
    filters += ["setsar=1",
                f"fps={output_frame_rate(info.r_frame_rate, info.avg_frame_rate)}",
                "format=yuv420p"]
    return [*_ffmpeg_prefix(src, demuxer),
            "-map", "0:V:0", "-an", "-sn", "-dn",  # V: not cover art, as above
            "-vf", ",".join(filters),
            "-c:v", "libx264", "-profile:v", "high", "-level", "4.0",
            "-pix_fmt", "yuv420p",
            "-crf", "27", "-maxrate", f"{maxrate_kbps}k",
            "-bufsize", f"{2 * maxrate_kbps}k", "-preset", "medium",
            "-g", "60", "-keyint_min", "60", "-sc_threshold", "0", "-threads", "4",
            *_OUTPUT_FLAGS, dst]


# --- Running ---------------------------------------------------------------


def _stderr_tail(cmd, stderr):
    """The last lines of ffmpeg's stderr, with the file paths in ``cmd``
    replaced, so the log says what went wrong without naming files."""
    text = (stderr or b"").decode("utf-8", "replace")
    for arg in cmd:
        if arg.startswith("/") and len(arg) > 1:
            text = text.replace(arg, "<file>")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return " | ".join(lines[-STDERR_TAIL_LINES:])


# 124: timeout stopped ffmpeg at the limit. 137 (128 + SIGKILL) or -9: ffmpeg
# was SIGKILLed, which is the -k kill only if the limit had been reached;
# otherwise something else killed it (the OOM killer, an operator).
_TIMED_OUT = 124
_KILLED = {137, -9}


def run_ffmpeg(cmd):
    """Run one ffmpeg argv (no shell). Raises :class:`ConversionError`.

    On failure the tail of ffmpeg's stderr goes to the log, paths removed; the
    error itself, which the admin shows, stays short.
    """
    timed_out = f"ffmpeg timed out after {FFMPEG_TIMEOUT_SECONDS} s"
    began = time.monotonic()
    try:
        # Python's own limit stays above timeout's limit plus its -k grace, so
        # timeout (not Python) ends ffmpeg; Python killing timeout first would
        # leave ffmpeg running with no parent.
        completed = subprocess.run(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=FFMPEG_TIMEOUT_SECONDS + FFMPEG_KILL_AFTER_SECONDS + 30)
    except subprocess.TimeoutExpired:
        raise ConversionError(timed_out)
    except OSError as exc:
        raise ConversionError(f"ffmpeg could not be started ({exc.strerror})")
    if completed.returncode == 0:
        return
    _logger.warning("ffmpeg failed with status %d: %s", completed.returncode,
                    _stderr_tail(cmd, completed.stderr))
    elapsed = time.monotonic() - began
    if completed.returncode == _TIMED_OUT or (
            completed.returncode in _KILLED and elapsed >= FFMPEG_TIMEOUT_SECONDS):
        raise ConversionError(timed_out)
    raise ConversionError(f"ffmpeg exited with status {completed.returncode}")


def _encode(src, dst, demuxer, info):
    maxrate = bitrate_ceiling_kbps(info.duration or MAX_DURATION_SECONDS)
    run_ffmpeg(build_encode_command(src, dst, demuxer, info, maxrate))
    size = os.path.getsize(dst)
    if size <= MAX_SERVED_BYTES:
        return ConversionResult("encode", size, maxrate, 1)
    retry_rate = int(maxrate * RETRY_FACTOR)
    _logger.info("Encode was %d bytes at %d kbit/s; retrying at %d kbit/s",
                 size, maxrate, retry_rate)
    run_ffmpeg(build_encode_command(src, dst, demuxer, info, retry_rate))
    size = os.path.getsize(dst)
    if size > MAX_SERVED_BYTES:
        raise ConversionError(
            f"the converted file was still {size / 1_000_000:.1f} MB, over the "
            f"{MAX_SERVED_BYTES // 1_000_000} MB limit; try a shorter or calmer clip")
    return ConversionResult("encode", size, retry_rate, 2)


def convert(src, dst, demuxer, info, src_size):
    """Write a web-ready MP4 of at most :data:`MAX_SERVED_BYTES` to ``dst``.

    Stream-copies when :func:`can_stream_copy` allows it (falling back to an
    encode if the copy fails), otherwise encodes. Raises
    :class:`ConversionError` on failure; ``dst`` may then hold a partial file.
    """
    if can_stream_copy(info, src_size):
        try:
            run_ffmpeg(build_copy_command(src, dst, demuxer))
            size = os.path.getsize(dst)
            if size <= MAX_SERVED_BYTES:
                return ConversionResult("copy", size, None, 1)
        except ConversionError as exc:
            _logger.info("Stream copy failed (%s); encoding instead", exc)
    return _encode(src, dst, demuxer, info)
