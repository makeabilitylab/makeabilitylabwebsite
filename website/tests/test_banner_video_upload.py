"""
Integration tests for banner video uploads (#1468): the upload is kept as the
original, converted in the background, and only the converted MP4 is served.

ffprobe and ffmpeg are patched out (``video_utils.probe`` / ``video_utils.convert``);
the real commands are covered by ``RealFfmpegTests`` in ``test_video_utils.py``.

Rules these tests follow:

* ``DatabaseTestCase`` is a ``TestCase``, so ``transaction.on_commit`` callbacks
  never fire by themselves. Every save that may queue a conversion runs inside
  ``self.captureOnCommitCallbacks(...)``, and the test asserts how many callbacks
  were registered.
* ``settings_test.py`` sets ``BANNER_VIDEO_CONVERT_INLINE = True``, so a captured
  callback runs the job in the test thread. One test turns that off and checks
  that a daemon thread is started after the commit, not before.

The new modules are imported in ``setUp`` (not at module level) so the guard
test at the bottom still runs on code that predates them.
"""

import datetime
import os
import re
import shutil
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone

from website.models import Banner
from website.tests.base import DatabaseTestCase

# An ISO-BMFF header (the bytes a real .mov/.mp4 starts with) plus filler.
MOV_BYTES = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  " + b"\x00" * 2000


def _upload(name="clip.mov", content=MOV_BYTES, size=None):
    upload = SimpleUploadedFile(name, content, content_type="video/quicktime")
    if size is not None:
        upload.size = size  # pretend it is bigger without allocating it
    return upload


def _data(**overrides):
    data = {"title": "Clip", "caption": "", "link": "", "alt_text": "",
            "cropping": "", "landing_page": "on"}
    data.update(overrides)
    return data


class _MediaRootMixin:
    """Gives each test its own MEDIA_ROOT and imports the #1468 modules."""

    def setUp(self):
        super().setUp()
        self.media_root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media_root, ignore_errors=True)
        override = override_settings(MEDIA_ROOT=self.media_root)
        override.enable()
        self.addCleanup(override.disable)

        from website.admin.banner_admin import BannerAdminForm
        from website.utils import banner_video_jobs, video_utils
        self.BannerAdminForm = BannerAdminForm
        self.jobs = banner_video_jobs
        self.vu = video_utils

    # --- patch helpers ------------------------------------------------------

    def info(self, **overrides):
        fields = dict(width=1920, height=1080, rotation=0, duration=8.0,
                      codec="hevc", pix_fmt="yuv420p10le", r_frame_rate="30/1",
                      avg_frame_rate="30/1", color_transfer=None)
        fields.update(overrides)
        return self.vu.VideoInfo(**fields)

    def patch_tools(self, info=None, convert=None, available=True):
        """Patch ffmpeg availability, the probe and the converter."""
        probe = mock.patch.object(self.vu, "probe", return_value=info or self.info())
        conv = mock.patch.object(self.vu, "convert",
                                 side_effect=convert or self.fake_convert())
        avail = mock.patch.object(self.vu, "ffmpeg_available", return_value=available)
        self.probe_mock = probe.start()
        self.convert_mock = conv.start()
        avail.start()
        for p in (probe, conv, avail):
            self.addCleanup(p.stop)

    def fake_convert(self, size=1_500_000, before=None):
        """A convert() stand-in that writes `size` bytes to dst."""
        vu = self.vu

        def fake(src, dst, demuxer, info, src_size):
            if before:
                before()
            with open(dst, "wb") as f:
                f.truncate(size)
            return vu.ConversionResult(mode="encode", size=size,
                                       maxrate_kbps=2500, attempts=1)
        return fake

    # --- form helpers ------------------------------------------------------

    def form(self, data=None, files=None, instance=None):
        return self.BannerAdminForm(data=data or _data(), files=files or {},
                                    instance=instance)

    def save_upload(self, upload=None, instance=None, execute=True, expect_callbacks=1,
                    data=None):
        form = self.form(data=data, files={"video": upload or _upload()}, instance=instance)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=execute) as callbacks:
            banner = form.save()
        self.assertEqual(len(callbacks), expect_callbacks)
        return banner, callbacks

    def stored(self, *parts):
        return os.path.join(self.media_root, *parts)

    def files_under(self, subdir):
        root = self.stored(subdir)
        if not os.path.isdir(root):
            return []
        return sorted(n for n in os.listdir(root)
                      if os.path.isfile(os.path.join(root, n)))

    def make_pending(self, banner=None, **fields):
        """A banner whose original is stored and whose job has started."""
        banner = banner or Banner.objects.create(title="Pending", landing_page=True, **fields)
        name = default_storage.save("banner/videos/originals/" + "a" * 32 + ".mov",
                                    ContentFile(MOV_BYTES))
        Banner.objects.filter(pk=banner.pk).update(
            video_original=name, video_conversion_started=timezone.now())
        banner.refresh_from_db()
        return banner


class BannerVideoUploadTests(_MediaRootMixin, DatabaseTestCase):

    def test_upload_is_stored_as_original_not_as_video(self):
        self.patch_tools()
        banner, _ = self.save_upload(execute=False)
        banner.refresh_from_db()
        self.assertFalse(banner.video)
        self.assertTrue(banner.video_original.name.startswith("banner/videos/originals/"))
        self.assertTrue(default_storage.exists(banner.video_original.name))
        self.assertIsNotNone(banner.video_conversion_started)
        self.convert_mock.assert_not_called()  # nothing runs before the commit

    def test_original_name_is_server_generated(self):
        self.patch_tools()
        banner, _ = self.save_upload(_upload("Secret Trip To Somewhere.mov"), execute=False)
        name = banner.video_original.name
        self.assertRegex(name, r"^banner/videos/originals/[0-9a-f]{32}\.mov$")
        self.assertNotIn("Secret", name)

    def test_successful_conversion_sets_mp4_and_clears_job(self):
        self.patch_tools()
        banner, _ = self.save_upload()
        banner.refresh_from_db()
        self.assertRegex(banner.video.name, r"^banner/videos/[0-9a-f]{32}\.mp4$")
        self.assertTrue(default_storage.exists(banner.video.name))
        self.assertEqual(default_storage.size(banner.video.name), 1_500_000)
        self.assertIsNone(banner.video_conversion_started)
        self.assertEqual(banner.video_conversion_error, "")
        # The original is kept on success.
        self.assertTrue(default_storage.exists(banner.video_original.name))
        self.assertEqual(banner.video_status, "ready")

    def test_failed_conversion_keeps_original_and_records_error(self):
        def boom(*args):
            raise self.vu.ConversionError("ffmpeg exited with status 1")
        self.patch_tools(convert=boom)
        existing = Banner.objects.create(title="Old", video="banner/videos/old.mp4")
        banner, _ = self.save_upload(instance=existing)
        banner.refresh_from_db()
        self.assertEqual(banner.video.name, "banner/videos/old.mp4")
        self.assertIn("status 1", banner.video_conversion_error)
        self.assertIsNone(banner.video_conversion_started)
        self.assertTrue(default_storage.exists(banner.video_original.name))
        self.assertEqual(banner.video_status, "failed")

    def test_result_over_cap_is_never_served(self):
        # Even if convert() returned a file over 10 MB, the job must not serve it.
        self.patch_tools(convert=self.fake_convert(size=10_000_001))
        banner, _ = self.save_upload()
        banner.refresh_from_db()
        self.assertFalse(banner.video)
        self.assertIn("10 MB", banner.video_conversion_error)
        self.assertEqual([n for n in self.files_under("banner/videos") if n.endswith(".mp4")], [])

    def test_superseded_job_changes_nothing(self):
        # Ways a running job is superseded mid-encode: a new upload (a new
        # original and start time) or "Convert again" (a new start time only).
        # Each of the two filters on the final UPDATE must hold on its own.
        cases = {
            "new upload": lambda pk: Banner.objects.filter(pk=pk).update(
                video_original="banner/videos/originals/" + "b" * 32 + ".mov",
                video_conversion_started=timezone.now() + datetime.timedelta(seconds=5)),
            "convert again": lambda pk: Banner.objects.filter(pk=pk).update(
                video_conversion_started=timezone.now() + datetime.timedelta(seconds=5)),
            # Belt and braces: the original alone also identifies the job.
            "original replaced, same start": lambda pk: Banner.objects.filter(pk=pk).update(
                video_original="banner/videos/originals/" + "c" * 32 + ".mov"),
        }
        for label, supersede in cases.items():
            with self.subTest(label):
                holder = {}
                self.patch_tools(convert=self.fake_convert(
                    before=lambda: supersede(holder["pk"])))
                banner = Banner.objects.create(title=label, landing_page=True)
                holder["pk"] = banner.pk
                self.save_upload(instance=banner)
                banner.refresh_from_db()
                self.assertFalse(banner.video, label)
                self.assertIsNotNone(banner.video_conversion_started)
                self.assertEqual(banner.video_conversion_error, "")
                # The superseded job's output is deleted.
                self.assertEqual(
                    [n for n in self.files_under("banner/videos") if n.endswith(".mp4")], [])

    def test_cleared_video_cancels_running_job(self):
        self.patch_tools()
        existing = Banner.objects.create(title="Has video", video="banner/videos/old.mp4")
        banner, callbacks = self.save_upload(instance=existing, execute=False)
        original = banner.video_original.name
        job = callbacks[0]

        banner = Banner.objects.get(pk=banner.pk)  # the admin reloads on POST
        form = self.form(data=_data(**{"video-clear": "on"}), instance=banner)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True):
            form.save()
        banner.refresh_from_db()
        self.assertFalse(banner.video)
        self.assertIsNone(banner.video_conversion_started)
        self.assertFalse(banner.video_original)
        self.assertFalse(default_storage.exists(original))

        job()  # the first job finishes now
        banner.refresh_from_db()
        self.assertFalse(banner.video)
        self.assertEqual(banner.video_conversion_error, "")

    def test_invalid_other_field_stores_nothing_and_registers_no_job(self):
        self.patch_tools()
        form = self.form(data=_data(title="x" * 51), files={"video": _upload()})
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            self.assertFalse(form.is_valid())
        self.assertIn("title", form.errors)
        self.assertEqual(len(callbacks), 0)
        self.assertEqual(self.files_under("banner/videos/originals"), [])
        self.assertEqual(Banner.objects.count(), 0)

    def test_small_in_memory_upload_is_probed(self):
        seen = {}

        def probe(path, demuxer):
            with open(path, "rb") as f:
                seen["bytes"] = f.read()
            seen["demuxer"] = demuxer
            return self.info()
        self.patch_tools()
        self.probe_mock.side_effect = probe
        form = self.form(files={"video": _upload()})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(seen["bytes"], MOV_BYTES)
        self.assertEqual(seen["demuxer"], "mov")

    def test_unreadable_upload_is_a_field_error(self):
        self.patch_tools()
        self.probe_mock.side_effect = self.vu.VideoRejected("This file couldn't be read as a video.")
        form = self.form(files={"video": _upload()})
        self.assertFalse(form.is_valid())
        self.assertIn("couldn't be read", " ".join(form.errors["video"]))

    def test_upload_over_ceiling_is_a_field_error(self):
        self.patch_tools()
        form = self.form(files={"video": _upload(size=250_000_001)})
        self.assertFalse(form.is_valid())
        self.assertIn("250 MB", " ".join(form.errors["video"]))
        self.probe_mock.assert_not_called()
        form = self.form(files={"video": _upload(size=250_000_000)})
        self.assertTrue(form.is_valid(), form.errors)

    def test_clip_over_60s_is_a_field_error(self):
        self.patch_tools(info=self.info(duration=61))
        form = self.form(files={"video": _upload()})
        self.assertFalse(form.is_valid())
        self.assertIn("60", " ".join(form.errors["video"]))

    def test_portrait_upload_is_a_field_error(self):
        self.patch_tools(info=self.info(rotation=90))
        form = self.form(files={"video": _upload()})
        self.assertFalse(form.is_valid())
        self.assertIn("portrait", " ".join(form.errors["video"]).lower())

    def test_renamed_payload_is_still_refused_before_probing(self):
        self.patch_tools()
        form = self.form(files={"video": _upload(content=b"<html>hi</html>")})
        self.assertFalse(form.is_valid())
        self.probe_mock.assert_not_called()

    def test_editing_another_field_mid_conversion_keeps_the_job(self):
        # Only a new upload or "Clear" may drop the kept original and cancel
        # the running job; a title edit on a banner that already has a video
        # must not (#1477 review 2).
        self.patch_tools()
        banner = self.make_pending(Banner.objects.create(
            title="Converting", landing_page=True, video="banner/videos/old.mp4"))
        original, started = banner.video_original.name, banner.video_conversion_started
        form = self.form(data=_data(title="Renamed mid-conversion"), instance=banner)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            form.save()
        self.assertEqual(len(callbacks), 0)
        banner.refresh_from_db()
        self.assertEqual(banner.title, "Renamed mid-conversion")
        self.assertEqual(banner.video_original.name, original)
        self.assertEqual(banner.video_conversion_started, started)
        self.assertEqual(banner.video.name, "banner/videos/old.mp4")
        self.assertTrue(default_storage.exists(original))

    def test_unchanged_video_is_not_probed_again(self):
        self.patch_tools()
        banner = Banner.objects.create(title="Has video", video="banner/videos/old.mp4")
        form = self.form(data=_data(title="Renamed"), instance=banner)
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            form.save()
        self.assertEqual(len(callbacks), 0)
        self.probe_mock.assert_not_called()
        banner.refresh_from_db()
        self.assertEqual(banner.video.name, "banner/videos/old.mp4")
        self.assertIsNone(banner.video_conversion_started)

    def test_without_ffmpeg_small_upload_is_kept_and_large_one_rejected(self):
        self.patch_tools(available=False)
        banner, _ = self.save_upload(_upload("small.mp4"), expect_callbacks=0)
        banner.refresh_from_db()
        self.assertTrue(banner.video.name.startswith("banner/videos/small"))
        self.assertFalse(banner.video_original)
        self.assertIsNone(banner.video_conversion_started)
        self.probe_mock.assert_not_called()

        form = self.form(files={"video": _upload("big.mov", size=10_000_001)})
        self.assertFalse(form.is_valid())
        self.assertIn("cannot convert videos right now", " ".join(form.errors["video"]))

    def test_without_ffmpeg_help_text_says_so(self):
        self.patch_tools(available=False)
        field = self.form().fields["video"]
        self.assertIn("cannot convert videos right now", str(field.help_text))
        # It replaces the normal text rather than contradicting it.
        self.assertNotIn("250 MB", str(field.help_text))
        self.assertNotIn("converts it", str(field.help_text))
        # The browser check uses the limit that applies now.
        self.assertEqual(field.widget.attrs["data-max-upload-bytes"],
                         str(self.vu.MAX_SERVED_BYTES))
        self.patch_tools(available=True)
        field = self.form().fields["video"]
        self.assertNotIn("cannot convert videos right now", str(field.help_text))
        self.assertEqual(field.widget.attrs["data-max-upload-bytes"],
                         str(self.vu.MAX_UPLOAD_BYTES))

    def test_without_ffmpeg_direct_upload_drops_the_stale_original(self):
        # Upload A with ffmpeg (kept as the original), then B without. B is
        # served as is, so A's original, job and error must go: otherwise
        # "Convert again" would replace B with a conversion of A (#1477 review).
        self.patch_tools()
        banner, _ = self.save_upload()
        banner = Banner.objects.get(pk=banner.pk)
        first_original = banner.video_original.name
        Banner.objects.filter(pk=banner.pk).update(video_conversion_error="old failure")
        banner.refresh_from_db()

        self.patch_tools(available=False)
        banner, _ = self.save_upload(_upload("b.mp4"), instance=banner)
        banner.refresh_from_db()
        self.assertTrue(banner.video.name.startswith("banner/videos/b"))
        self.assertFalse(banner.video_original)
        self.assertIsNone(banner.video_conversion_started)
        self.assertEqual(banner.video_conversion_error, "")
        self.assertFalse(default_storage.exists(first_original))

    def test_disallowed_extension_with_video_header_is_refused(self):
        # validate_video_upload is the only check on the convert path:
        # video_original has no validators and keeps the upload's extension.
        self.patch_tools()
        for name in ("clip.html", "clip.svg", "clip.avi"):
            with self.subTest(name):
                form = self.form(files={"video": _upload(name)})
                self.assertFalse(form.is_valid())
                self.assertIn("video", form.errors)
        self.probe_mock.assert_not_called()

    def test_size_messages_use_one_decimal(self):
        self.patch_tools()
        form = self.form(files={"video": _upload(size=250_400_000)})
        self.assertFalse(form.is_valid())
        self.assertIn("250.4 MB", " ".join(form.errors["video"]))

    def test_inline_form_is_banner_admin_form(self):
        from website.admin.project_admin import BannerInline
        self.assertTrue(issubclass(BannerInline.form, self.BannerAdminForm))

    @override_settings(BANNER_VIDEO_CONVERT_INLINE=False)
    def test_thread_started_after_commit_when_not_inline(self):
        self.patch_tools()
        with mock.patch.object(self.jobs.threading, "Thread") as thread:
            banner, callbacks = self.save_upload(execute=False)
            thread.assert_not_called()  # nothing before the commit
            callbacks[0]()
        thread.assert_called_once()
        kwargs = thread.call_args.kwargs
        self.assertTrue(kwargs["daemon"])
        self.assertEqual(kwargs["args"][0], banner.pk)
        self.assertEqual(kwargs["args"][1], banner.video_original.name)
        thread.return_value.start.assert_called_once()
        self.convert_mock.assert_not_called()  # the thread (mocked) does the work

    def test_job_older_than_30_minutes_reads_as_interrupted(self):
        banner = self.make_pending()
        self.assertEqual(banner.video_status, "converting")
        banner.video_conversion_started = timezone.now() - datetime.timedelta(minutes=29)
        self.assertEqual(banner.video_status, "converting")
        banner.video_conversion_started = timezone.now() - datetime.timedelta(minutes=31)
        self.assertEqual(banner.video_status, "interrupted")

    def test_convert_again_action_restarts_from_original(self):
        from website.admin.admin_site import ml_admin_site
        from website.admin.banner_admin import BannerAdmin
        self.patch_tools()
        banner = self.make_pending()
        Banner.objects.filter(pk=banner.pk).update(
            video_conversion_started=None, video_conversion_error="ffmpeg timed out")
        no_original = Banner.objects.create(title="Nothing to convert")
        admin = BannerAdmin(Banner, ml_admin_site)
        request = RequestFactory().post("/")
        with mock.patch.object(admin, "message_user") as message_user, \
                self.captureOnCommitCallbacks(execute=True) as callbacks:
            admin.convert_video_again(
                request, Banner.objects.filter(pk__in=[banner.pk, no_original.pk]))
        self.assertEqual(len(callbacks), 1)
        message_user.assert_called()
        banner.refresh_from_db()
        self.assertTrue(banner.video.name.endswith(".mp4"))
        self.assertEqual(banner.video_conversion_error, "")
        self.assertIsNone(banner.video_conversion_started)
        self.convert_mock.assert_called_once()
        self.assertEqual(self.convert_mock.call_args.args[0],
                         default_storage.path(banner.video_original.name))

    def test_replacing_video_deletes_superseded_original(self):
        self.patch_tools()
        banner, _ = self.save_upload()
        first = Banner.objects.get(pk=banner.pk).video_original.name
        self.assertTrue(default_storage.exists(first))
        banner, _ = self.save_upload(instance=Banner.objects.get(pk=banner.pk))
        banner.refresh_from_db()
        self.assertNotEqual(banner.video_original.name, first)
        self.assertFalse(default_storage.exists(first))
        self.assertTrue(default_storage.exists(banner.video_original.name))

    def test_deleting_banner_deletes_original(self):
        self.patch_tools()
        banner, _ = self.save_upload()
        banner.refresh_from_db()
        original, video = banner.video_original.name, banner.video.name
        banner.delete()
        self.assertFalse(default_storage.exists(original))
        self.assertFalse(default_storage.exists(video))

    def test_public_pages_never_reference_original(self):
        self.patch_tools()
        project = self.make_project(name="Clip Project", short_name="clipproject",
                                    is_visible=True)
        banner = Banner.objects.create(title="Public", landing_page=True, project=project)
        self.save_upload(instance=banner, data=_data(title="Public", project=str(project.pk)))
        banner.refresh_from_db()
        self.assertEqual(banner.project, project)
        self.assertTrue(banner.video and banner.video_original)
        for url in (reverse("website:index"),
                    reverse("website:project", args=[project.short_name])):
            html = self.client.get(url).content.decode()
            self.assertIn(banner.video.name, html, url)
            self.assertNotIn("originals/", html, url)
            self.assertNotIn(banner.video_original.name, html, url)

    def test_banner_with_only_unconverted_original_is_not_shown(self):
        project = self.make_project(name="Pending Project", short_name="pendingproject",
                                    is_visible=True)
        pending = self.make_pending(
            Banner.objects.create(title="PendingOnlyBanner", landing_page=True,
                                  project=project))
        # The landing view queries favourites and the rest separately.
        self.make_pending(Banner.objects.create(title="PendingFavouriteBanner",
                                                landing_page=True, favorite=True))
        Banner.objects.create(title="TitleOnlyBanner", landing_page=True, project=project)
        urls = (reverse("website:index"),
                reverse("website:project", args=[project.short_name]))
        for url in urls:
            html = self.client.get(url).content.decode()
            self.assertNotIn("PendingOnlyBanner", html, url)
            self.assertNotIn("PendingFavouriteBanner", html, url)
            self.assertIn("TitleOnlyBanner", html, url)  # existing behaviour kept
        Banner.objects.filter(pk=pending.pk).update(video="banner/videos/done.mp4")
        for url in urls:
            self.assertIn("PendingOnlyBanner", self.client.get(url).content.decode(), url)

    def test_log_lines_use_ids_and_sizes(self):
        self.patch_tools()
        with self.assertLogs("website.utils.banner_video_jobs", level="INFO") as logs:
            banner, _ = self.save_upload(_upload("Secret Trip To Somewhere.mov"))
        banner.refresh_from_db()
        text = "\n".join(logs.output)
        self.assertIn(f"Banner {banner.pk} ", text)
        self.assertIn("1500000", text)          # output size in bytes
        self.assertIn(str(len(MOV_BYTES)), text)  # original size in bytes
        self.assertNotIn("Secret", text)
        self.assertNotIn("originals/", text)
        self.assertNotIn(banner.video.name, text)


class BannerVideoJobRunnerTests(_MediaRootMixin, DatabaseTestCase):
    """The job runner's plumbing and the "Convert again" action's edges."""

    def admin(self):
        from website.admin.admin_site import ml_admin_site
        from website.admin.banner_admin import BannerAdmin
        return BannerAdmin(Banner, ml_admin_site)

    def test_thread_closes_its_database_connection(self):
        with mock.patch.object(self.jobs, "run_job") as run_job, \
                mock.patch.object(self.jobs.connection, "close") as close:
            self.jobs._thread_main(1, "x", None)
        run_job.assert_called_once_with(1, "x", None)
        close.assert_called_once()

    def test_jobs_take_an_exclusive_lock(self):
        import fcntl
        self.patch_tools()
        with mock.patch.object(self.jobs.fcntl, "flock", wraps=fcntl.flock) as flock:
            self.save_upload()
        # Django's file storage locks files too; keep only the job lock's calls.
        ops = [c.args[1] for c in flock.call_args_list
               if getattr(c.args[0], "name", None) == self.jobs._lock_path()]
        self.assertEqual(ops, [fcntl.LOCK_EX, fcntl.LOCK_UN])

    def test_job_superseded_before_it_starts_does_no_work(self):
        self.patch_tools()
        banner, callbacks = self.save_upload(execute=False)
        self.probe_mock.reset_mock()  # the form probed the upload; the job must not
        Banner.objects.filter(pk=banner.pk).update(
            video_conversion_started=timezone.now() + datetime.timedelta(seconds=5))
        callbacks[0]()
        self.convert_mock.assert_not_called()
        self.probe_mock.assert_not_called()

    def test_convert_again_needs_ffmpeg(self):
        self.patch_tools(available=False)
        banner = self.make_pending()
        Banner.objects.filter(pk=banner.pk).update(video_conversion_started=None)
        admin = self.admin()
        with mock.patch.object(admin, "message_user") as message_user, \
                self.captureOnCommitCallbacks(execute=True) as callbacks:
            admin.convert_video_again(RequestFactory().post("/"),
                                      Banner.objects.filter(pk=banner.pk))
        self.assertEqual(len(callbacks), 0)
        self.assertIn("cannot convert", message_user.call_args.args[1])
        banner.refresh_from_db()
        self.assertIsNone(banner.video_conversion_started)

    def test_convert_again_requires_change_permission(self):
        self.assertEqual(tuple(self.admin().convert_video_again.allowed_permissions),
                         ("change",))

    def test_convert_again_supersedes_a_running_job(self):
        self.patch_tools()
        banner = self.make_pending()
        old_start = banner.video_conversion_started
        admin = self.admin()
        with mock.patch.object(admin, "message_user"), \
                self.captureOnCommitCallbacks(execute=False) as callbacks:
            admin.convert_video_again(RequestFactory().post("/"),
                                      Banner.objects.filter(pk=banner.pk))
        self.assertEqual(len(callbacks), 1)
        banner.refresh_from_db()
        self.assertGreater(banner.video_conversion_started, old_start)

    def test_size_backstop_is_wired_and_matches_the_cap(self):
        from website.utils import upload_validators
        self.assertEqual(upload_validators.BANNER_VIDEO_MAX_BYTES, self.vu.MAX_SERVED_BYTES)
        validators = Banner._meta.get_field("video").validators
        self.assertIn(upload_validators.validate_banner_video_size, validators)


def _browser_post_data(html):
    """What a browser would submit for the admin form in ``html``: every named
    input, select and textarea with its current value (no files, no buttons,
    no empty-form templates)."""
    from html.parser import HTMLParser

    class Scraper(HTMLParser):
        def __init__(self):
            super().__init__()
            self.data, self.select, self.multiple = {}, None, False
            self.first, self.chosen, self.textarea = None, False, None

        def handle_starttag(self, tag, attrs):
            a = dict(attrs)
            name = a.get("name")
            if tag == "input" and name:
                kind = a.get("type", "text")
                if kind in ("checkbox", "radio"):
                    if "checked" in a:
                        self.data[name] = a.get("value", "on")
                elif kind not in ("file", "submit", "button"):
                    self.data[name] = a.get("value", "")
            elif tag == "select" and name:
                self.select, self.multiple = name, "multiple" in a
                self.first, self.chosen = None, False
            elif tag == "option" and self.select:
                if self.first is None:
                    self.first = a.get("value", "")
                if "selected" in a:
                    self.chosen = True
                    if self.multiple:
                        self.data.setdefault(self.select, []).append(a.get("value", ""))
                    else:
                        self.data[self.select] = a.get("value", "")
            elif tag == "textarea" and name:
                self.textarea = name
                self.data[name] = ""

        def handle_endtag(self, tag):
            if tag == "select" and self.select:
                if not self.chosen and not self.multiple:
                    self.data[self.select] = self.first or ""
                self.select = None
            elif tag == "textarea":
                self.textarea = None

        def handle_data(self, data):
            if self.textarea:
                self.data[self.textarea] += data

    scraper = Scraper()
    scraper.feed(html)
    return {k: v for k, v in scraper.data.items()
            if "__prefix__" not in k and k != "csrfmiddlewaretoken"}


class BannerVideoAdminViewTests(_MediaRootMixin, DatabaseTestCase):
    """Uploads through the real admin views. BannerAdmin saves with
    ``commit=False`` (the job is queued from the wrapped ``save_m2m``), and the
    project page saves banners through its inline formset; both must queue
    the conversion and tell the editor (#1477 review, finding 4)."""

    def setUp(self):
        super().setUp()
        user = get_user_model().objects.create_superuser("root", "r@example.com", "pw")
        self.client.force_login(user)
        self.patch_tools()

    def messages(self, response):
        from django.contrib.messages import get_messages
        return [str(m) for m in get_messages(response.wsgi_request)]

    def test_banner_add_view_queues_conversion_and_says_so(self):
        data = {"title": "Added", "caption": "", "link": "", "alt_text": "",
                "cropping": "", "landing_page": "on", "project": "", "video": _upload()}
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            response = self.client.post(reverse("admin:website_banner_add"), data)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(len(callbacks), 1)
        banner = Banner.objects.get(title="Added")
        self.assertRegex(banner.video.name, r"^banner/videos/[0-9a-f]{32}\.mp4$")
        self.assertTrue(banner.video_original)
        self.assertTrue(any("being converted" in m for m in self.messages(response)))

    def test_project_inline_upload_queues_conversion_and_says_so(self):
        project = self.make_project(name="Inline Project", short_name="inlineproject",
                                    is_visible=True)
        url = reverse("admin:website_project_change", args=[project.pk])
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        data = _browser_post_data(page.content.decode())
        data["banner_set-0-title"] = "Inline banner"
        data["banner_set-0-video"] = _upload()
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            response = self.client.post(url, data)
        self.assertEqual(response.status_code, 302,
                         getattr(response, "context", None) and [
                             fs.formset.errors for fs in response.context["inline_admin_formsets"]])
        self.assertEqual(len(callbacks), 1)
        banner = Banner.objects.get(project=project)
        self.assertTrue(banner.video.name.endswith(".mp4"))
        self.assertTrue(any("being converted" in m for m in self.messages(response)))


class BannerAdminSaveGuardTests(DatabaseTestCase):
    """**(guard)** Passes on master: the admin re-reads the banner on POST, so a
    form opened before a conversion finished does not undo the new video."""

    def test_form_save_after_finished_conversion_keeps_new_video(self):
        user = get_user_model().objects.create_superuser("root", "r@example.com", "pw")
        self.client.force_login(user)
        banner = Banner.objects.create(title="Before", video="banner/videos/old.mp4")
        url = reverse("admin:website_banner_change", args=[banner.pk])
        page = self.client.get(url)  # the editor opens the form ...
        self.assertEqual(page.status_code, 200)
        # ... a background conversion finishes ...
        Banner.objects.filter(pk=banner.pk).update(video="banner/videos/converted.mp4")
        # ... and the editor saves a title change without touching the video.
        response = self.client.post(url, {
            "title": "After", "caption": "", "link": "", "alt_text": "",
            "cropping": "", "landing_page": "on", "project": "",
        })
        self.assertEqual(response.status_code, 302, getattr(response, "context", None)
                         and response.context["adminform"].form.errors)
        banner.refresh_from_db()
        self.assertEqual(banner.title, "After")
        self.assertEqual(banner.video.name, "banner/videos/converted.mp4")
