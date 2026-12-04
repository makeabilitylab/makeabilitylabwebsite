"""
Tests for website.utils.video_utils, the ffprobe/ffmpeg layer behind banner
video conversion (#1468).

Two styles:

* **Unit** (``SimpleTestCase``, ``subprocess.run`` patched): the probe parser,
  the upload checks, the stream-copy rule, the bitrate and frame-rate rules,
  and the exact ffmpeg command lines. These need no ffmpeg.
* **RealFfmpegTests**: builds short clips with ffmpeg's own test source and runs
  the real commands. The command line is the product, and a mock cannot tell a
  working flag from a typo or from a flag one ffmpeg version lacks. The class
  skips when ffmpeg is absent, so the suite stays green on a laptop or an old
  image; set ``REQUIRE_FFMPEG=1`` (CI does) to turn that skip into a failure.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from django.test import SimpleTestCase

from website.utils import video_utils
from website.utils.video_utils import (
    ConversionError,
    VideoInfo,
    VideoRejected,
)


def _info(**overrides):
    """A landscape 1080p30 H.264 clip; override any field."""
    fields = dict(
        width=1920, height=1080, rotation=0, duration=8.0, codec="h264",
        pix_fmt="yuv420p", r_frame_rate="30/1", avg_frame_rate="30/1",
        color_transfer=None,
    )
    fields.update(overrides)
    return VideoInfo(**fields)


def _ffprobe_json(streams=None, duration="8.000000"):
    if streams is None:
        streams = [{
            "codec_type": "video", "codec_name": "h264", "width": 1920,
            "height": 1080, "pix_fmt": "yuv420p", "r_frame_rate": "30/1",
            "avg_frame_rate": "30/1",
        }]
    fmt = {"format_name": "mov,mp4,m4a,3gp,3g2,mj2"}
    if duration is not None:
        fmt["duration"] = duration
    return {"streams": streams, "format": fmt}


def _completed(returncode=0, stdout=b"", stderr=b""):
    return subprocess.CompletedProcess(args=[], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


class ProbeTests(SimpleTestCase):

    def test_probe_parses_ffprobe_json(self):
        data = _ffprobe_json(streams=[
            {"codec_type": "audio", "codec_name": "aac"},
            {"codec_type": "video", "codec_name": "hevc", "width": 3840,
             "height": 2160, "pix_fmt": "yuv420p10le", "r_frame_rate": "30/1",
             "avg_frame_rate": "30/1", "color_transfer": "arib-std-b67",
             "side_data_list": [{"side_data_type": "Display Matrix",
                                 "rotation": -90}]},
        ], duration="12.5")
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(stdout=json.dumps(data).encode())):
            info = video_utils.probe("/tmp/x.mov", "mov")
        self.assertEqual(info.width, 3840)
        self.assertEqual(info.height, 2160)
        self.assertEqual(info.rotation, -90)
        self.assertEqual(info.duration, 12.5)
        self.assertEqual(info.codec, "hevc")
        self.assertEqual(info.pix_fmt, "yuv420p10le")
        self.assertEqual(info.color_transfer, "arib-std-b67")

    def test_probe_command_forces_demuxer_and_whitelists_file_protocol(self):
        cmd = video_utils.build_probe_command("/tmp/x.mov", "mov")
        self.assertEqual(cmd[0], "ffprobe")
        self.assertIn("-protocol_whitelist", cmd)
        self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "file")
        self.assertEqual(cmd[cmd.index("-f") + 1], "mov")
        self.assertLess(cmd.index("-f"), cmd.index("/tmp/x.mov"))

    def test_probe_rejects_file_without_video_stream_even_when_ffprobe_exits_zero(self):
        data = _ffprobe_json(streams=[{"codec_type": "audio", "codec_name": "aac"}])
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(stdout=json.dumps(data).encode())):
            with self.assertRaises(VideoRejected):
                video_utils.probe("/tmp/x.mp4", "mov")

    def test_probe_ignores_cover_art_stream(self):
        data = _ffprobe_json(streams=[{
            "codec_type": "video", "codec_name": "mjpeg", "width": 600,
            "height": 600, "disposition": {"attached_pic": 1},
        }])
        with self.assertRaises(VideoRejected):
            video_utils.parse_probe(data)

    def test_probe_rejects_when_ffprobe_fails_or_times_out(self):
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(returncode=1, stderr=b"moov atom not found")):
            with self.assertRaises(VideoRejected):
                video_utils.probe("/tmp/x.mp4", "mov")
        with mock.patch.object(video_utils.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("ffprobe", 30)):
            with self.assertRaises(VideoRejected):
                video_utils.probe("/tmp/x.mp4", "mov")
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(stdout=b"not json")):
            with self.assertRaises(VideoRejected):
                video_utils.probe("/tmp/x.mp4", "mov")

    def test_demuxer_follows_signature(self):
        self.assertEqual(video_utils.demuxer_for_header(b"\x00\x00\x00\x18ftypmp42"), "mov")
        self.assertEqual(video_utils.demuxer_for_header(b"\x1aE\xdf\xa3\x01"), "matroska")
        self.assertIsNone(video_utils.demuxer_for_header(b"#EXTM3U\n"))


class UploadCheckTests(SimpleTestCase):

    def test_accepts_ordinary_landscape_clip(self):
        video_utils.check_upload(_info())  # no exception

    def test_rejects_clip_over_60_seconds(self):
        with self.assertRaisesRegex(VideoRejected, r"60\.6 seconds long.*at most 60 seconds"):
            video_utils.check_upload(_info(duration=60.6))
        video_utils.check_upload(_info(duration=60.0))

    def test_clip_at_60_seconds_with_container_overhang_is_accepted(self):
        # A real 60 s clip at 29.97 fps probes as 60.027 s (#1477 review).
        video_utils.check_upload(_info(duration=60.027))
        video_utils.check_upload(_info(duration=60.5))

    def test_rejects_frame_over_4096(self):
        with self.assertRaises(VideoRejected):
            video_utils.check_upload(_info(width=4097, height=2160))
        video_utils.check_upload(_info(width=4096, height=2160))

    def test_rejects_pq_transfer(self):
        with self.assertRaisesRegex(VideoRejected, "HDR"):
            video_utils.check_upload(_info(color_transfer="smpte2084"))
        # HLG is converted, not refused.
        video_utils.check_upload(_info(color_transfer="arib-std-b67"))

    def test_rejects_unknown_duration(self):
        with self.assertRaises(VideoRejected):
            video_utils.check_upload(_info(duration=None))

    def test_portrait_detected_from_rotation_side_data(self):
        # A phone clip: stored 1920x1080, rotated 90 on display.
        self.assertTrue(video_utils.is_portrait(_info(rotation=90)))
        self.assertTrue(video_utils.is_portrait(_info(rotation=-90)))
        self.assertTrue(video_utils.is_portrait(_info(width=1080, height=1920)))
        self.assertFalse(video_utils.is_portrait(_info(rotation=180)))
        self.assertFalse(video_utils.is_portrait(_info(width=1080, height=1920, rotation=90)))
        with self.assertRaisesRegex(VideoRejected, "(?i)portrait"):
            video_utils.check_upload(_info(rotation=90))


class StreamCopyRuleTests(SimpleTestCase):

    def test_stream_copy_allowed_for_small_h264_yuv420p(self):
        self.assertTrue(video_utils.can_stream_copy(_info(), 2_000_000))
        self.assertTrue(video_utils.can_stream_copy(_info(), 10_000_000))

    def test_stream_copy_refused_when_not_h264(self):
        self.assertFalse(video_utils.can_stream_copy(_info(codec="hevc"), 2_000_000))

    def test_stream_copy_refused_when_not_yuv420p(self):
        self.assertFalse(video_utils.can_stream_copy(_info(pix_fmt="yuv420p10le"), 2_000_000))

    def test_stream_copy_refused_when_over_10mb(self):
        self.assertFalse(video_utils.can_stream_copy(_info(), 10_000_001))

    def test_stream_copy_refused_when_larger_than_1080p(self):
        self.assertFalse(video_utils.can_stream_copy(_info(width=2560, height=1440), 2_000_000))

    def test_stream_copy_refused_for_hlg(self):
        self.assertFalse(video_utils.can_stream_copy(
            _info(color_transfer="arib-std-b67"), 2_000_000))


class CommandTests(SimpleTestCase):

    def _encode_cmd(self, info=None, maxrate=2500):
        return video_utils.build_encode_command(
            "/tmp/in.mov", "/tmp/out.mp4", "mov", info or _info(), maxrate)

    def _vf(self, cmd):
        return cmd[cmd.index("-vf") + 1]

    def test_command_drops_audio_strips_metadata_and_sets_faststart(self):
        for cmd in (self._encode_cmd(),
                    video_utils.build_copy_command("/tmp/in.mov", "/tmp/out.mp4", "mov")):
            self.assertIn("-an", cmd)
            self.assertEqual(cmd[cmd.index("-movflags") + 1], "+faststart")
            self.assertEqual(cmd[cmd.index("-map_metadata") + 1], "-1")
            # Capital V: video streams that are not attached pictures, the same
            # rule parse_probe uses. "0:v:0" can pick cover art (#1477 review).
            self.assertEqual(cmd[cmd.index("-map") + 1], "0:V:0")
            self.assertEqual(cmd[-1], "/tmp/out.mp4")
        cmd = self._encode_cmd()
        self.assertEqual(cmd[cmd.index("-pix_fmt") + 1], "yuv420p")
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "libx264")
        self.assertIn("format=yuv420p", self._vf(cmd))

    def test_command_forces_demuxer_and_uses_no_shell(self):
        cmd = self._encode_cmd()
        self.assertIsInstance(cmd, list)
        self.assertEqual(cmd[cmd.index("-f") + 1], "mov")
        self.assertLess(cmd.index("-f"), cmd.index("-i"))
        self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "file")
        self.assertLess(cmd.index("-protocol_whitelist"), cmd.index("-i"))
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed()) as run:
            video_utils.run_ffmpeg(cmd)
        self.assertIs(run.call_args.args[0], cmd)
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_command_is_wrapped_in_timeout(self):
        for cmd in (self._encode_cmd(),
                    video_utils.build_copy_command("/tmp/in.mov", "/tmp/out.mp4", "mov")):
            # -k: if ffmpeg ignores SIGTERM, timeout SIGKILLs it 10 s later
            # instead of waiting (and being killed itself, orphaning ffmpeg).
            self.assertEqual(cmd[:4], ["timeout", "-k", "10",
                                       str(video_utils.FFMPEG_TIMEOUT_SECONDS)])
            self.assertEqual(cmd[4:7], ["nice", "-n", "10"])
            self.assertEqual(cmd[7], "ffmpeg")

    def test_encode_fits_inside_1600x900_without_cropping(self):
        vf = self._vf(self._encode_cmd())
        self.assertIn("min(1600,iw)", vf)
        self.assertIn("min(900,ih)", vf)
        self.assertIn("force_original_aspect_ratio=decrease", vf)
        self.assertNotIn("crop", vf)

    def test_bitrate_ceiling_follows_duration(self):
        self.assertEqual(video_utils.bitrate_ceiling_kbps(8), 2500)
        self.assertEqual(video_utils.bitrate_ceiling_kbps(60), 1200)
        self.assertEqual(video_utils.bitrate_ceiling_kbps(36), 2000)
        cmd = self._encode_cmd(maxrate=1200)
        self.assertEqual(cmd[cmd.index("-maxrate") + 1], "1200k")
        self.assertEqual(cmd[cmd.index("-bufsize") + 1], "2400k")

    def test_frame_rate_rule_handles_variable_rate_and_caps_at_30(self):
        rate = video_utils.output_frame_rate
        self.assertEqual(rate("24/1", "24/1"), "24")
        self.assertEqual(rate("30000/1001", "30000/1001"), "30000/1001")
        self.assertEqual(rate("60/1", "60/1"), "30")
        # Variable-rate phone clip: r_frame_rate is meaningless, use avg.
        self.assertEqual(rate("90000/1", "2997/100"), "30")
        self.assertEqual(rate("600/1", "24/1"), "24")
        self.assertEqual(rate("0/0", "0/0"), "30")
        vf = self._vf(self._encode_cmd(_info(r_frame_rate="24/1", avg_frame_rate="24/1")))
        self.assertIn("fps=24", vf)

    def test_hlg_source_gets_tone_mapping_filters(self):
        sdr = self._vf(self._encode_cmd())
        self.assertNotIn("tonemap", sdr)
        hlg = self._vf(self._encode_cmd(_info(color_transfer="arib-std-b67")))
        self.assertIn("tonemap=hable", hlg)
        self.assertIn("zscale=t=linear", hlg)
        # The tone mapping runs after the downscale.
        self.assertLess(hlg.index("scale="), hlg.index("zscale"))


class ConvertTests(SimpleTestCase):
    """video_utils.convert(): stream copy or encode, size check, one retry."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.src = os.path.join(self.tmp, "in.mov")
        self.dst = os.path.join(self.tmp, "out.mp4")
        with open(self.src, "wb") as f:
            f.write(b"\x00" * 100)

    def _writes(self, *sizes):
        """A run_ffmpeg stand-in that writes outputs of the given sizes in turn."""
        sizes = list(sizes)

        def fake(cmd):
            with open(cmd[-1], "wb") as f:
                f.truncate(sizes.pop(0))
        return fake

    def test_retry_runs_once_when_result_is_over_cap(self):
        info = _info(codec="hevc", duration=12)
        with mock.patch.object(video_utils, "run_ffmpeg",
                               side_effect=self._writes(10_000_001, 9_000_000)) as run:
            result = video_utils.convert(self.src, self.dst, "mov", info, 50_000_000)
        self.assertEqual(run.call_count, 2)
        first, second = (c.args[0] for c in run.call_args_list)
        self.assertEqual(first[first.index("-maxrate") + 1], "2500k")
        self.assertEqual(second[second.index("-maxrate") + 1], "1875k")
        self.assertEqual(result.size, 9_000_000)
        self.assertEqual(result.mode, "encode")

    def test_conversion_fails_when_retry_is_still_over_cap(self):
        info = _info(codec="hevc")
        with mock.patch.object(video_utils, "run_ffmpeg",
                               side_effect=self._writes(12_000_000, 10_000_001)) as run:
            with self.assertRaisesRegex(ConversionError, "10 MB"):
                video_utils.convert(self.src, self.dst, "mov", info, 50_000_000)
        self.assertEqual(run.call_count, 2)

    def test_result_at_exactly_the_cap_is_served(self):
        with mock.patch.object(video_utils, "run_ffmpeg",
                               side_effect=self._writes(10_000_000)) as run:
            result = video_utils.convert(self.src, self.dst, "mov",
                                         _info(codec="hevc"), 50_000_000)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(result.size, 10_000_000)

    def test_over_cap_stream_copy_falls_back_to_encode(self):
        with mock.patch.object(video_utils, "run_ffmpeg",
                               side_effect=self._writes(10_000_001, 2_000_000)) as run:
            result = video_utils.convert(self.src, self.dst, "mov", _info(), 9_000_000)
        self.assertEqual(run.call_count, 2)
        self.assertEqual(result.mode, "encode")
        self.assertEqual(result.size, 2_000_000)

    def test_small_h264_is_stream_copied(self):
        with mock.patch.object(video_utils, "run_ffmpeg",
                               side_effect=self._writes(1_000_000)) as run:
            result = video_utils.convert(self.src, self.dst, "mov", _info(), 1_200_000)
        self.assertEqual(result.mode, "copy")
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[cmd.index("-c") + 1], "copy")

    def test_python_limit_outlasts_the_timeout_wrapper(self):
        # If Python's subprocess timeout fired first it would kill `timeout`
        # and orphan ffmpeg, which is what -k exists to prevent.
        cmd = video_utils.build_copy_command(self.src, self.dst, "mov")
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed()) as run:
            video_utils.run_ffmpeg(cmd)
        self.assertGreater(run.call_args.kwargs["timeout"],
                           video_utils.FFMPEG_TIMEOUT_SECONDS
                           + video_utils.FFMPEG_KILL_AFTER_SECONDS)

    def test_failure_log_keeps_only_the_last_lines_and_the_status(self):
        cmd = video_utils.build_copy_command(self.src, self.dst, "mov")
        stderr = "".join(f"line {i}\n" for i in range(1, 9)).encode()
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(returncode=3, stderr=stderr)), \
                self.assertLogs("website.utils.video_utils", level="WARNING") as logs:
            with self.assertRaises(ConversionError):
                video_utils.run_ffmpeg(cmd)
        text = "\n".join(logs.output)
        self.assertIn("status 3", text)
        self.assertIn("line 4 | line 5 | line 6 | line 7 | line 8", text)
        self.assertNotIn("line 3", text)

    def test_failure_logs_stderr_tail_without_paths(self):
        cmd = video_utils.build_copy_command(self.src, self.dst, "mov")
        stderr = (f"{self.src}: Invalid data found when processing input\n"
                  f"Error opening output {self.dst}\nboom at the end\n").encode()
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(returncode=1, stderr=stderr)), \
                self.assertLogs("website.utils.video_utils", level="WARNING") as logs:
            with self.assertRaises(ConversionError):
                video_utils.run_ffmpeg(cmd)
        text = "\n".join(logs.output)
        self.assertIn("boom at the end", text)
        self.assertIn("Invalid data found", text)
        self.assertNotIn(self.src, text)
        self.assertNotIn(self.dst, text)

    def test_conversion_fails_on_ffmpeg_error_and_on_timeout(self):
        cmd = video_utils.build_copy_command(self.src, self.dst, "mov")
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(returncode=1, stderr=b"boom")):
            with self.assertRaisesRegex(ConversionError, "status 1"):
                video_utils.run_ffmpeg(cmd)
        # coreutils `timeout` exits 124 when it stops ffmpeg; with -k it can
        # end as 137 (128 + SIGKILL), or be reported as killed by signal 9.
        limit = video_utils.FFMPEG_TIMEOUT_SECONDS
        for code in (124, 137, -9):
            with mock.patch.object(video_utils.subprocess, "run",
                                   return_value=_completed(returncode=code)), \
                    mock.patch.object(video_utils.time, "monotonic",
                                      side_effect=[0.0, limit + 10.0]):
                with self.assertRaisesRegex(ConversionError, "timed out"):
                    video_utils.run_ffmpeg(cmd)
        # A SIGKILL well before the limit is something else (the OOM killer,
        # an operator), not the timeout (#1477 review 2).
        for code in (137, -9):
            with mock.patch.object(video_utils.subprocess, "run",
                                   return_value=_completed(returncode=code)), \
                    mock.patch.object(video_utils.time, "monotonic",
                                      side_effect=[0.0, 1.5]):
                with self.assertRaisesRegex(ConversionError, f"status {code}$"):
                    video_utils.run_ffmpeg(cmd)
        with mock.patch.object(video_utils.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("timeout", 330)):
            with self.assertRaisesRegex(ConversionError, "timed out"):
                video_utils.run_ffmpeg(cmd)
        # And convert() passes the failure on rather than serving anything.
        with mock.patch.object(video_utils.subprocess, "run",
                               return_value=_completed(returncode=1)):
            with self.assertRaises(ConversionError):
                video_utils.convert(self.src, self.dst, "mov", _info(codec="hevc"), 50_000_000)


def _moov_children_udta_first(data):
    """Return an MP4 with its moov box's children reordered so udta comes
    right after mvhd, which makes ffmpeg list the attached picture first."""
    import struct
    pos, out = 0, []
    while pos < len(data):
        size, kind = struct.unpack(">I4s", data[pos:pos + 8])
        if size == 1:
            size = struct.unpack(">Q", data[pos + 8:pos + 16])[0]
        elif size == 0:
            size = len(data) - pos
        box = data[pos:pos + size]
        if kind == b"moov":
            children, p = [], 8
            while p < len(box):
                child_size, child_kind = struct.unpack(">I4s", box[p:p + 8])
                children.append((child_kind, box[p:p + child_size]))
                p += child_size
            children.sort(key=lambda c: {b"mvhd": 0, b"udta": 1}.get(c[0], 2))
            box = box[:8] + b"".join(c[1] for c in children)
        out.append(box)
        pos += size
    return b"".join(out)


def _require_ffmpeg():
    return os.environ.get("REQUIRE_FFMPEG") == "1"


_HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


@unittest.skipIf(not _HAVE_FFMPEG and not _require_ffmpeg(),
                 "ffmpeg/ffprobe not installed (set REQUIRE_FFMPEG=1 to make this a failure)")
class RealFfmpegTests(SimpleTestCase):
    """Runs the real commands against clips made with ffmpeg's test source."""

    def setUp(self):
        if not _HAVE_FFMPEG:
            self.fail("REQUIRE_FFMPEG=1 but ffmpeg/ffprobe are not on PATH")
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _make(self, name, *args):
        path = os.path.join(self.tmp, name)
        subprocess.run(["ffmpeg", "-v", "error", "-y", *args, path], check=True)
        return path

    def _streams(self, path):
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
             "-show_format", path], check=True, capture_output=True).stdout
        return json.loads(out)

    def _demuxer(self, path):
        with open(path, "rb") as f:
            return video_utils.demuxer_for_header(f.read(64))

    def test_encode_produces_web_ready_mp4(self):
        src = self._make(
            "src.mov",
            "-f", "lavfi", "-i", "testsrc2=size=2560x1440:rate=60:duration=3",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=3",
            "-c:v", "libx264", "-pix_fmt", "yuv444p", "-c:a", "aac", "-shortest")
        info = video_utils.probe(src, self._demuxer(src))
        dst = os.path.join(self.tmp, "out.mp4")
        result = video_utils.convert(src, dst, "mov", info, os.path.getsize(src))
        self.assertEqual(result.mode, "encode")
        data = self._streams(dst)
        self.assertEqual([s["codec_type"] for s in data["streams"]], ["video"])
        video = data["streams"][0]
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual(video["pix_fmt"], "yuv420p")
        self.assertLessEqual(video["width"], 1600)
        self.assertLessEqual(video["height"], 900)
        self.assertEqual(video["r_frame_rate"], "30/1")
        with open(dst, "rb") as f:
            head = f.read(4096)
        # +faststart: the index (moov) comes before the media data (mdat).
        self.assertIn(b"moov", head)
        self.assertLessEqual(os.path.getsize(dst), video_utils.MAX_SERVED_BYTES)

    def test_stream_copy_strips_location_tag(self):
        src = self._make(
            "tagged.mov",
            "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=2",
            "-c:v", "libx264", "-pix_fmt", "yuv420p",
            "-metadata", "location=+47.6062-122.3321/", "-metadata", "title=secret")
        self.assertIn("location", json.dumps(self._streams(src)["format"].get("tags", {})))
        info = video_utils.probe(src, "mov")
        dst = os.path.join(self.tmp, "copy.mp4")
        result = video_utils.convert(src, dst, "mov", info, os.path.getsize(src))
        self.assertEqual(result.mode, "copy")
        tags = json.dumps(self._streams(dst)["format"].get("tags", {}))
        self.assertNotIn("location", tags)
        self.assertNotIn("secret", tags)

    def test_hlg_source_comes_out_8bit_bt709(self):
        src = self._make(
            "hlg.mov",
            "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=2",
            "-c:v", "libx265", "-pix_fmt", "yuv420p10le",
            "-color_primaries", "bt2020", "-color_trc", "arib-std-b67",
            "-colorspace", "bt2020nc", "-tag:v", "hvc1")
        info = video_utils.probe(src, "mov")
        self.assertTrue(video_utils.is_hlg(info))
        video_utils.check_upload(info)
        dst = os.path.join(self.tmp, "sdr.mp4")
        video_utils.convert(src, dst, "mov", info, os.path.getsize(src))
        video = self._streams(dst)["streams"][0]
        self.assertEqual(video["pix_fmt"], "yuv420p")
        self.assertEqual(video.get("color_transfer"), "bt709")
        self.assertEqual(video.get("color_primaries"), "bt709")

    def test_cover_art_ahead_of_the_video_is_not_served(self):
        """An MP4 whose attached picture is stream 0 (its udta box precedes the
        video trak). probe() skips the picture; the commands must too."""
        vid = self._make("v.mp4", "-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:duration=2",
                         "-c:v", "libx264", "-pix_fmt", "yuv420p")
        cover = self._make("cover.png", "-f", "lavfi", "-i", "color=c=red:size=320x180",
                           "-frames:v", "1")
        art = self._make("art.mp4", "-i", vid, "-i", cover, "-map", "0", "-map", "1",
                         "-c", "copy", "-disposition:v:1", "attached_pic")
        crafted = os.path.join(self.tmp, "art-first.mp4")
        with open(art, "rb") as f, open(crafted, "wb") as out:
            out.write(_moov_children_udta_first(f.read()))
        streams = self._streams(crafted)["streams"]
        self.assertEqual(streams[0]["disposition"]["attached_pic"], 1, "fixture: art first")
        info = video_utils.probe(crafted, "mov")
        self.assertEqual(info.codec, "h264")
        dst = os.path.join(self.tmp, "out.mp4")
        video_utils.convert(crafted, dst, "mov", info, os.path.getsize(crafted))
        out_streams = self._streams(dst)["streams"]
        self.assertEqual([(x["codec_name"], x["width"]) for x in out_streams], [("h264", 640)])

    def test_garbage_file_is_rejected(self):
        path = os.path.join(self.tmp, "garbage.mp4")
        with open(path, "wb") as f:
            f.write(b"\x00\x00\x00\x18ftypmp42" + os.urandom(4000))
        with self.assertRaises(VideoRejected):
            video_utils.probe(path, "mov")

    def test_playlist_renamed_mp4_is_rejected(self):
        path = os.path.join(self.tmp, "list.mp4")
        with open(path, "wb") as f:
            f.write(b"#EXTM3U\n#EXTINF:1,\nfile:///etc/passwd\n")
        self.assertIsNone(self._demuxer(path))
        with self.assertRaises(VideoRejected):
            video_utils.probe(path, "mov")
