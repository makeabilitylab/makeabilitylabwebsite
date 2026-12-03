"""
Background conversion of banner videos (#1468).

The admin request only stores the upload as ``Banner.video_original`` and sets
``video_conversion_started``; the conversion runs after the transaction
commits, in a daemon thread of the same Gunicorn worker. There is no task
queue: a handful of uploads a month doesn't justify a new service, and a thread
needs nothing from CSE IT.

How a job behaves:

* **One at a time.** A file lock (``fcntl.flock``) in the container's temp
  directory serializes jobs across Gunicorn's three workers. The kernel drops
  the lock if a worker dies.
* **Identity.** A job is (banner id, original's stored name, start time). It
  applies its result with one ``UPDATE`` filtered on all three, so a job that
  was superseded (a new upload, "Convert again", the video cleared, the banner
  deleted) changes nothing and deletes its own output.
* **Failure** is recorded in ``video_conversion_error``; the original and the
  previous video stay.
* **A killed worker** leaves ``video_conversion_started`` set, which the admin
  shows as "interrupted" after ``STALE_JOB_MINUTES``; "Convert again" restarts
  it from the kept original. ffmpeg runs under ``timeout``, so it ends itself
  even with no parent.
* **Logging** records banner ids, sizes, bitrates and timings, never file
  names: the uploaded name is the editor's, and the stored names are not
  needed to diagnose anything.

Tests set ``BANNER_VIDEO_CONVERT_INLINE = True`` so a captured ``on_commit``
callback runs the job in the test thread.
"""

import fcntl
import logging
import os
import shutil
import tempfile
import threading
import time
from contextlib import contextmanager

from django.conf import settings
from django.core.files import File
from django.core.files.storage import default_storage
from django.db import connection, transaction

from website.utils import video_utils
from website.utils.fileutils import UniquePathAndRename

_logger = logging.getLogger(__name__)

#: Longest error text kept on the banner (the column is 500 characters).
_MAX_ERROR_LENGTH = 500


def _lock_path():
    # Per-uid so a lock file left by another user can't block us.
    return os.path.join(tempfile.gettempdir(), f"makelab-banner-video-{os.getuid()}.lock")


@contextmanager
def _job_lock():
    """Hold an exclusive lock so only one conversion runs at a time."""
    with open(_lock_path(), "a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def queue_conversion(banner):
    """Register this banner's current job to start after the commit.

    The job's identity is read now, from the saved banner, so a later change
    to the instance can't alter which job runs.
    """
    banner_id = banner.pk
    original_name = banner.video_original.name
    started = banner.video_conversion_started
    transaction.on_commit(lambda: schedule(banner_id, original_name, started))


def schedule(banner_id, original_name, started):
    """Run the job inline (tests) or in a daemon thread (servers)."""
    if getattr(settings, "BANNER_VIDEO_CONVERT_INLINE", False):
        run_job(banner_id, original_name, started)
        return
    thread = threading.Thread(target=_thread_main, args=(banner_id, original_name, started),
                              name=f"banner-video-{banner_id}", daemon=True)
    thread.start()


def _thread_main(banner_id, original_name, started):
    try:
        run_job(banner_id, original_name, started)
    finally:
        # A thread opens its own database connection; close it so it isn't
        # left for the server to time out.
        connection.close()


def _current(banner_id, original_name, started):
    """The banner rows this job may still write to (empty if superseded)."""
    from website.models import Banner
    return Banner.objects.filter(pk=banner_id, video_original=original_name,
                                 video_conversion_started=started)


def run_job(banner_id, original_name, started):
    """Convert one banner's original; never raises."""
    try:
        with _job_lock():
            _convert(banner_id, original_name, started)
    except Exception:  # a thread has no one to report to; log and move on
        _logger.exception("Banner %s video conversion crashed", banner_id)
        _record_failure(banner_id, original_name, started, "unexpected error (see the log)")


def _record_failure(banner_id, original_name, started, reason):
    try:
        _current(banner_id, original_name, started).update(
            video_conversion_started=None,
            video_conversion_error=str(reason)[:_MAX_ERROR_LENGTH])
    except Exception:
        _logger.exception("Banner %s: could not record a conversion failure", banner_id)


def _convert(banner_id, original_name, started):
    from website.models import Banner

    if not _current(banner_id, original_name, started).exists():
        _logger.info("Banner %s video job skipped: superseded before it started", banner_id)
        return

    src = default_storage.path(original_name)
    src_size = os.path.getsize(src)
    with open(src, "rb") as handle:
        demuxer = video_utils.demuxer_for_header(handle.read(64))
    if demuxer is None:
        _record_failure(banner_id, original_name, started, "the file is not a video")
        return

    began = time.monotonic()
    workdir = tempfile.mkdtemp(prefix="banner-video-")
    try:
        dst = os.path.join(workdir, "out.mp4")
        try:
            info = video_utils.probe(src, demuxer)
            result = video_utils.convert(src, dst, demuxer, info, src_size)
        except (video_utils.VideoRejected, video_utils.ConversionError) as exc:
            _logger.warning("Banner %s video conversion failed after %.1f s "
                            "(original %d bytes): %s",
                            banner_id, time.monotonic() - began, src_size, exc)
            _record_failure(banner_id, original_name, started, exc)
            return

        # Never serve a file over the cap, whatever convert() returned.
        size = os.path.getsize(dst)
        if size > video_utils.MAX_SERVED_BYTES:
            _logger.warning("Banner %s video conversion produced %d bytes, over the cap",
                            banner_id, size)
            _record_failure(banner_id, original_name, started,
                            f"the converted file was over "
                            f"{video_utils.MAX_SERVED_BYTES // 1_000_000} MB")
            return

        target = UniquePathAndRename(Banner.VIDEO_UPLOAD_DIR, False)(None, "video.mp4")
        with open(dst, "rb") as handle:
            stored_name = default_storage.save(target, File(handle))
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    updated = _current(banner_id, original_name, started).update(
        video=stored_name, video_conversion_started=None, video_conversion_error="")
    if not updated:
        default_storage.delete(stored_name)
        _logger.info("Banner %s video job superseded while converting; output discarded",
                     banner_id)
        return
    _logger.info("Banner %s video converted by %s in %.1f s: original %d bytes -> "
                 "%d bytes (maxrate %s kbit/s, %d pass(es))",
                 banner_id, result.mode, time.monotonic() - began, src_size,
                 result.size, result.maxrate_kbps, result.attempts)
