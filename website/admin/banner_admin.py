import os
import tempfile
from contextlib import contextmanager

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from easy_thumbnails.files import get_thumbnailer
from image_cropping import ImageCroppingMixin

from website.models import Banner
from website.admin.admin_site import ml_admin_site
from website.utils import banner_video_jobs, video_utils
from website.utils.upload_validators import validate_video_upload


@contextmanager
def _local_path(upload):
    """A filesystem path holding ``upload``'s bytes, for ffprobe.

    Uploads over 2.5 MB already stream to a temp file; smaller ones are held in
    memory, so they are written to one here and removed afterwards.
    """
    if hasattr(upload, "temporary_file_path"):
        yield upload.temporary_file_path()
        return
    suffix = os.path.splitext(upload.name)[1]
    with tempfile.NamedTemporaryFile(suffix=suffix) as handle:
        for chunk in upload.chunks():
            handle.write(chunk)
        handle.flush()
        upload.seek(0)
        yield handle.name


class BannerAdminForm(forms.ModelForm):
    """The banner form for both BannerAdmin and the project page's inline.

    A video upload is not stored as ``Banner.video`` (#1468). ``clean_video``
    checks it and decides, changing nothing; ``save()`` stores it as
    ``video_original``, marks the conversion as started and, after the
    transaction commits, a background job converts it and sets ``video`` to a
    web-ready MP4 of 10 MB or less. Until then the banner keeps its previous
    video (or shows its image).

    Without ffmpeg (an image built without it, or a local checkout ahead of
    the image), an upload of 10 MB
    or less is stored as ``video`` exactly as before, and a larger one is
    refused.
    """

    class Meta:
        model = Banner
        fields = '__all__'

    class Media:
        js = ('website/js/banner_video_size_check.js',)

    NO_FFMPEG_MESSAGE = ("This server cannot convert videos right now, so a banner video "
                         "must be 10 MB or less and is served as uploaded.")
    # Replaces the field's help text while ffmpeg is missing: the normal text
    # promises a conversion that can't happen.
    NO_FFMPEG_HELP_TEXT = (NO_FFMPEG_MESSAGE + " Use a landscape MP4 (H.264) or WebM file, "
                           "and please also add an image below: it is shown until the video "
                           "loads and to visitors who prefer reduced motion.")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._video_to_convert = None
        self.video_conversion_queued = False
        field = self.fields.get('video')
        if field is not None:
            # Read by banner_video_size_check.js, which stops an oversized
            # upload before it is sent; the server checks again.
            field.widget.attrs['accept'] = '.mp4,.webm,.mov,.m4v,video/mp4,video/webm,video/quicktime'
            if video_utils.ffmpeg_available():
                field.widget.attrs['data-max-upload-bytes'] = str(video_utils.MAX_UPLOAD_BYTES)
            else:
                field.widget.attrs['data-max-upload-bytes'] = str(video_utils.MAX_SERVED_BYTES)
                field.help_text = self.NO_FFMPEG_HELP_TEXT

    def clean_video(self):
        """Check a new upload and decide what to do with it. Stores nothing.

        Returns None for an upload that will be converted, so the instance's
        current ``video`` is left alone; ``save()`` takes it from there.
        """
        value = self.cleaned_data.get('video')
        self._video_to_convert = None
        if not isinstance(value, UploadedFile):
            return value  # unchanged, or False for "Clear"

        validate_video_upload(value)  # extension + signature
        if value.size > video_utils.MAX_UPLOAD_BYTES:
            raise ValidationError(
                f"This file is {value.size / 1_000_000:.1f} MB; a banner video upload can be "
                f"at most {video_utils.MAX_UPLOAD_BYTES // 1_000_000} MB.",
                code='video_upload_too_large')

        if not video_utils.ffmpeg_available():
            if value.size > video_utils.MAX_SERVED_BYTES:
                raise ValidationError(self.NO_FFMPEG_MESSAGE, code='no_ffmpeg')
            return value  # stored as Banner.video, as before #1468

        value.seek(0)
        demuxer = video_utils.demuxer_for_header(value.read(64))
        value.seek(0)
        if demuxer is None:  # validate_video_upload already insists on one
            raise ValidationError("This file couldn't be read as a video.", code='invalid_video')
        try:
            with _local_path(value) as path:
                info = video_utils.probe(path, demuxer)
            video_utils.check_upload(info)
        except video_utils.VideoRejected as exc:
            raise ValidationError(str(exc), code='video_rejected')

        self._video_to_convert = value
        return None

    def save(self, commit=True):
        """Store a checked upload as the original and queue its conversion.

        Clearing the video also clears the job and removes the original, so a
        job still running matches nothing when it finishes and can't put the
        video back. So does an upload stored directly (no ffmpeg), so "Convert
        again" can't later replace it with a conversion of an older upload. A
        superseded original is deleted once the new one is stored. Both happen
        after the commit, so a rollback keeps them.
        """
        instance = self.instance
        upload = self._video_to_convert
        cleared = self.cleaned_data.get('video') is False
        stored_directly = isinstance(self.cleaned_data.get('video'), UploadedFile)
        superseded = None
        if upload is not None or cleared or stored_directly:
            if instance.video_original:
                superseded = instance.video_original.name
            instance.video_conversion_error = ''
            instance.video_conversion_started = None
            instance.video_original = None
        if upload is not None:
            instance.video_original = upload  # stored by Banner.save() under a server-made name
            instance.video_conversion_started = timezone.now()
        self.video_conversion_queued = upload is not None

        saved = super().save(commit=commit)
        if upload is not None or superseded:
            if commit:
                self._after_instance_saved(instance, upload is not None, superseded)
            else:
                # The admin saves the instance itself, then calls save_m2m().
                save_m2m = self.save_m2m

                def save_m2m_then_queue():
                    save_m2m()
                    self._after_instance_saved(instance, upload is not None, superseded)
                self.save_m2m = save_m2m_then_queue
        return saved

    @staticmethod
    def _after_instance_saved(instance, queue, superseded):
        job = ((instance.pk, instance.video_original.name, instance.video_conversion_started)
               if queue else None)

        def on_commit():
            if superseded and (job is None or superseded != job[1]):
                default_storage.delete(superseded)
            if job is not None:
                banner_video_jobs.schedule(*job)
        transaction.on_commit(on_commit)


def conversion_queued_message(banner):
    """The message shown after a save that queued a conversion."""
    message = ("The video was received and is being converted to a web-ready MP4; "
               "this usually takes under a minute. Until it finishes, the banner keeps "
               "its current video or image. Reload the banner list to see the result.")
    if not banner.image:
        message += (" This banner has no image: please add one. It is shown while the "
                    "video loads and to visitors who prefer reduced motion.")
    return message


def video_status_text(banner):
    """Short text for a banner's video state, used in the list and the form."""
    status = banner.video_status
    if status == Banner.VIDEO_CONVERTING:
        return 'converting…'
    if status == Banner.VIDEO_INTERRUPTED:
        return 'interrupted'
    if status == Banner.VIDEO_FAILED:
        return f'conversion failed: {banner.video_conversion_error}'
    if status == Banner.VIDEO_READY:
        try:
            size = banner.video.size
        except (OSError, ValueError):
            return 'file missing'
        ext = os.path.splitext(banner.video.name)[1].lower()
        text = f'{size / 1_000_000:.1f} MB {ext}'
        if size > video_utils.MAX_SERVED_BYTES:
            text += ' (over 10 MB)'
        return text
    return '—'


def video_conversion_status_html(banner):
    """The change form's read-only "Video status" row, with the original's link."""
    if banner is None or banner.pk is None:
        return '—'
    text = video_status_text(banner)
    if not banner.video_original:
        return text
    try:
        size = f'{banner.video_original.size / 1_000_000:.1f} MB'
    except (OSError, ValueError):
        size = 'file missing'
    return format_html('{} · <a href="{}">original upload</a> ({})',
                       text, banner.video_original.url, size)


class MediaTypeFilter(admin.SimpleListFilter):
    """Right-sidebar filter to narrow banners by what media they carry.

    With ~200 banners, it's useful to isolate, e.g., the ones still missing
    an image/video ("No media") or the video banners. A banner can have both
    an image and a video, so "Has image" / "Has video" are not mutually
    exclusive; "No media" means neither is set.
    """
    title = 'media type'
    parameter_name = 'media_type'

    def lookups(self, request, model_admin):
        return (
            ('image', 'Has image'),
            ('video', 'Has video'),
            ('none', 'No media'),
        )

    def queryset(self, request, queryset):
        return self.filter_queryset(queryset, self.value())

    @staticmethod
    def filter_queryset(queryset, value):
        """Apply the media-type filter. Split out so it's unit-testable
        without constructing a full admin request."""
        no_image = Q(image='') | Q(image__isnull=True)
        no_video = Q(video='') | Q(video__isnull=True)
        if value == 'image':
            return queryset.exclude(no_image)
        if value == 'video':
            return queryset.exclude(no_video)
        if value == 'none':
            return queryset.filter(no_image & no_video)
        return queryset


@admin.register(Banner, site=ml_admin_site)
class BannerAdmin(ImageCroppingMixin, admin.ModelAdmin):
    form = BannerAdminForm

    # In Django, you can specify the order of fields using one of two methods:
    # - fields, a list of fields you want to display in order
    # - fieldsets, allows you to organize fields into sets
    fieldsets = [
        ('Banner Title and Caption', {'fields': ["title", "caption", "link"]}),
        ('Banner Video', {'fields': ["video", "video_conversion_status"]}),
        ('Banner Image', {'fields': ["image", "alt_text", "cropping"]}),
        ('Banner Pages', {'fields': ["landing_page", "project"]}),
        ('Banner Properties', {'fields': ["favorite", "date_added"]})
    ]

    # The list page is the main tool for managing the ~200 banners on prod, so
    # it leads with a visual thumbnail and exposes inline toggles (#1082).
    list_display = ('thumbnail', 'title', 'project', 'landing_page', 'favorite',
                    'date_added', 'video_status_column', 'get_media_url')
    # Most banners have no title, so the thumbnail must link too, or untitled
    # rows have nothing to click.
    list_display_links = ('thumbnail', 'title')
    list_editable = ('landing_page', 'favorite')

    # Right-sidebar filters + date drill-down + search (the asks in #1082).
    list_filter = ('landing_page', 'favorite', MediaTypeFilter, 'project')
    search_fields = ('title', 'caption', 'project__name', 'alt_text', 'link')
    date_hierarchy = 'date_added'
    ordering = ('-date_added',)
    list_per_page = 50

    autocomplete_fields = ['project']
    readonly_fields = ('date_added', 'video_conversion_status')

    actions = ('add_to_landing_page', 'remove_from_landing_page',
               'mark_favorite', 'unmark_favorite', 'convert_video_again')

    # 1600x500 is the banner's native aspect ratio; keep the list thumbnail
    # proportional so editors can recognize a banner at a glance.
    _THUMB_SIZE = (160, 50)

    @staticmethod
    def _thumbnail_alt(obj):
        """Text alternative for the changelist thumbnail.

        The thumbnail is the content of the row's edit link (and the row
        header), so it needs a name: the banner's alt text, else its project's
        name, else "Banner <id>".
        """
        for text in (obj.alt_text, obj.project.name if obj.project else None):
            if text and text.strip():
                return text.strip()
        return f"Banner {obj.pk}"

    def thumbnail(self, obj):
        """Small, cheap preview for the changelist. Uses easy_thumbnails so we
        don't ship 200 full-size banner images to the admin list page, and
        respects the editor-defined crop box. It links to the edit page, so an
        image gets a non-empty ``alt`` (see ``_thumbnail_alt``)."""
        if obj.image:
            try:
                thumb = get_thumbnailer(obj.image).get_thumbnail({
                    'size': self._THUMB_SIZE,
                    'box': obj.cropping,
                    'crop': True,
                    'detail': True,
                })
                return format_html(
                    '<img src="{}" width="160" height="50" alt="{}" '
                    'style="object-fit:cover;border-radius:3px;" />',
                    thumb.url, self._thumbnail_alt(obj))
            except Exception:
                return mark_safe('<span style="color:#c00;">image error</span>')
        if obj.video:
            return mark_safe('<span title="Background video">'
                             '<span aria-hidden="true">🎥</span> video</span>')
        return mark_safe('<span style="color:#999;">—</span>')
    thumbnail.short_description = 'Preview'

    def get_media_url(self, obj):
        """Either returns the video url or the image url, if specified"""
        media_url = obj.image.url if obj.image else obj.video.url if obj.video else None
        return format_html('<a href="{}">{}</a>', media_url, media_url) if media_url else None
    get_media_url.short_description = 'Media'

    @admin.display(description='Video')
    def video_status_column(self, obj):
        """Size and type of the served video, or the conversion's state (#1468)."""
        return video_status_text(obj)

    @admin.display(description='Video status')
    def video_conversion_status(self, obj):
        return video_conversion_status_html(obj)

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if getattr(form, 'video_conversion_queued', False):
            self.message_user(request, conversion_queued_message(obj), messages.INFO)

    @admin.action(description='Convert video again from the original upload',
                  permissions=['change'])
    def convert_video_again(self, request, queryset):
        """Restart conversion from the kept original: the way out of a failed
        or interrupted conversion, with no second upload."""
        if not video_utils.ffmpeg_available():
            self.message_user(request, BannerAdminForm.NO_FFMPEG_MESSAGE, messages.ERROR)
            return
        queued = skipped = 0
        for banner in queryset:
            if not banner.video_original:
                skipped += 1
                continue
            banner.video_conversion_started = timezone.now()
            banner.video_conversion_error = ''
            Banner.objects.filter(pk=banner.pk).update(
                video_conversion_started=banner.video_conversion_started,
                video_conversion_error='')
            banner_video_jobs.queue_conversion(banner)
            queued += 1
        message = f'{queued} banner video(s) queued for conversion.'
        if skipped:
            message += f' {skipped} had no original upload to convert.'
        self.message_user(request, message)

    @admin.action(description='Add selected banners to the landing page', permissions=['change'])
    def add_to_landing_page(self, request, queryset):
        updated = queryset.update(landing_page=True)
        self.message_user(request, f'{updated} banner(s) added to the landing page.')

    @admin.action(description='Remove selected banners from the landing page', permissions=['change'])
    def remove_from_landing_page(self, request, queryset):
        updated = queryset.update(landing_page=False)
        self.message_user(request, f'{updated} banner(s) removed from the landing page.')

    @admin.action(description='Mark selected banners as favorite', permissions=['change'])
    def mark_favorite(self, request, queryset):
        updated = queryset.update(favorite=True)
        self.message_user(request, f'{updated} banner(s) marked as favorite.')

    @admin.action(description='Unmark selected banners as favorite', permissions=['change'])
    def unmark_favorite(self, request, queryset):
        updated = queryset.update(favorite=False)
        self.message_user(request, f'{updated} banner(s) unmarked as favorite.')
