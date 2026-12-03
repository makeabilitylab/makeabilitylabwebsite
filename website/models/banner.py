import datetime

from django.core.exceptions import ValidationError
from django.db import models
from django.db.models import Q
from django.dispatch import receiver
from django.db.models.signals import pre_delete, post_save, m2m_changed, post_delete
from django.utils import timezone

from website.utils.fileutils import UniquePathAndRename
from website.utils.upload_validators import (
    validate_banner_video_size, validate_image_upload, validate_video_upload,
)
from website.utils.video_utils import STALE_JOB_MINUTES
from image_cropping import ImageRatioField
from website.utils.html_sanitize import is_safe_link

from .project import Project
from .sponsor import Sponsor

import os # for joining paths


class BannerQuerySet(models.QuerySet):
    def displayable(self):
        """Leave out banners whose only media is a video still being converted.

        A new video-only banner has nothing to show until its first conversion
        finishes (#1468), so it would be an empty slide. Banners with no media
        and no pending original (title-only slides) are kept, as before.
        """
        no_image = Q(image='') | Q(image__isnull=True)
        no_video = Q(video='') | Q(video__isnull=True)
        has_original = ~(Q(video_original='') | Q(video_original__isnull=True))
        return self.exclude(no_image & no_video & has_original)


class Banner(models.Model):
    UPLOAD_DIR = 'banner/' # relative path
    VIDEO_UPLOAD_DIR = os.path.join(UPLOAD_DIR, "videos")
    # Uploads are kept here, under server-generated names, and linked only from
    # the admin. Public pages only ever use the converted ``video`` (#1468).
    VIDEO_ORIGINALS_DIR = os.path.join(VIDEO_UPLOAD_DIR, "originals")

    # Values of the ``video_status`` property.
    VIDEO_NONE = 'none'
    VIDEO_READY = 'ready'
    VIDEO_CONVERTING = 'converting'
    VIDEO_INTERRUPTED = 'interrupted'
    VIDEO_FAILED = 'failed'

    objects = BannerQuerySet.as_manager()

    landing_page = models.BooleanField(default=False)
    landing_page.help_text = 'Check this box if this banner should appear on the landing page.'

    image = models.ImageField(blank=True, upload_to=UniquePathAndRename(UPLOAD_DIR, True), max_length=255, validators=[validate_image_upload])
    cropping = ImageRatioField('image', '1600x500', free_crop=False)
    image.help_text = 'After choosing an image, crop it right here using the cropper below — no need to save first.\
                      Please note that since we are using a responsive design with fixed height banners, your selected image may appear\
                      differently on various screens.'
    
    # The served file. Since #1468 the banner form stores an upload as
    # video_original and a background job sets this to the converted MP4;
    # validate_banner_video_size is the backstop that keeps anything over 10 MB
    # from being stored here through a form.
    video = models.FileField(upload_to=UniquePathAndRename(VIDEO_UPLOAD_DIR, True), blank=True, null=True,
                             validators=[validate_video_upload, validate_banner_video_size])
    video.help_text = ("A background video: MP4, WebM or MOV, landscape, up to 60 seconds and 250 MB. "
                       "The server converts it to a web-ready MP4 of 10 MB or less, usually within a minute, "
                       "and keeps your upload. Files over about 100 MB need a fast connection. "
                       "Please also add an image below: it is shown until the video loads, while it converts, "
                       "and to visitors who prefer reduced motion.")

    # The editor's upload, kept so a conversion can be re-run. Never rendered
    # publicly. Set by BannerAdminForm.save(), not by editors directly.
    video_original = models.FileField(upload_to=UniquePathAndRename(VIDEO_ORIGINALS_DIR, False),
                                      blank=True, null=True, editable=False, max_length=255)
    # Set when a conversion is queued; cleared when it finishes or fails. Also
    # identifies the job: a job only applies its result if this and
    # video_original still match what it started with.
    video_conversion_started = models.DateTimeField(blank=True, null=True, editable=False)
    # Why the last conversion failed ('' when it didn't).
    video_conversion_error = models.CharField(max_length=500, blank=True, default='', editable=False)
    
    alt_text = models.CharField(max_length=1024, blank=True, null=True)
    alt_text.help_text = "Please set the alt text for the banner"

    # You can optionally decide to link a banner to a project so it will show on its project page
    project = models.ForeignKey(Project, blank=True, null=True, on_delete=models.CASCADE)
    project.help_text = "If relevant, set the project associated with this banner"
    
    title = models.CharField(max_length=50, blank=True, null=True)
    title.help_text = "Titles are bold overlays on top of the banner"

    caption = models.CharField(max_length=1024, blank=True, null=True)
    caption.help_text = "If specified, captions are shown under the title"

    link = models.CharField(max_length=1024, blank=True, null=True)
    link.help_text = "If this banner is for a project, the hyperlink is autogenerated. Otherwise, specify a url if you want the banner to be hyperlinked, which will activate on a click"
    
    favorite = models.BooleanField(default=False)
    favorite.help_text = 'Check this box if this banner should appear before other (non-favorite) banner images on the same page.'
    
    date_added = models.DateField(auto_now_add=True)
    date_added.help_text = "This is an automatically set, readonly field. When there are many banners specified for a page, we prioritize more recently added banners"

    def clean(self):
        """Reject a ``link`` that is not an ordinary web address.

        ``link`` is a free-text field that ends up in an ``href``, so it is held
        to http(s) URLs and same-site paths (see ``is_safe_link``). The template
        applies the same check, so a row saved before this rule is not linked.
        """
        super().clean()
        if self.link and not is_safe_link(self.link):
            raise ValidationError({
                'link': "Enter a full web address starting with http:// or https://, "
                        "or a path on this site starting with / (for example /projects/).",
            })

    def __str__(self):
        return f"Title={self.title} Project={self.project} LandingPage={self.landing_page} Favorite={self.favorite}"

    @property
    def video_mime_type(self):
        """The ``<source type>`` for the served video, or '' to omit it.

        A ``.mov`` gets no type on purpose: Chromium doesn't claim
        ``video/quicktime``, so a truthful type would make it skip a file it can
        play, while with no type it fetches the file and decides.
        """
        if not self.video:
            return ''
        ext = os.path.splitext(self.video.name)[1].lower()
        return {'.mp4': 'video/mp4', '.m4v': 'video/mp4', '.webm': 'video/webm'}.get(ext, '')

    @property
    def video_status(self):
        """One of the VIDEO_* values: the state of this banner's video.

        A job that started more than ``STALE_JOB_MINUTES`` ago and never
        finished (the worker was killed or the container restarted) reads as
        interrupted; "Convert again" in the admin restarts it.
        """
        if self.video_conversion_started:
            age = timezone.now() - self.video_conversion_started
            if age > datetime.timedelta(minutes=STALE_JOB_MINUTES):
                return self.VIDEO_INTERRUPTED
            return self.VIDEO_CONVERTING
        if self.video_conversion_error:
            return self.VIDEO_FAILED
        if self.video:
            return self.VIDEO_READY
        return self.VIDEO_NONE


@receiver(pre_delete, sender=Banner)
def banner_delete(sender, instance, **kwargs):
    # delete image file (if it exists)
    if instance.image:
        instance.image.delete(False)

    # delete video file (if it exists)
    if instance.video:
        instance.video.delete(False)

    # delete the kept upload (if it exists); a job still running for this
    # banner then matches no row and deletes its own output (#1468)
    if instance.video_original:
        instance.video_original.delete(False)
