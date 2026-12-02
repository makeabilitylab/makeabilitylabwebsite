"""
Regression tests for the Banner admin list-management tooling (#1082).

With ~200 banners on production, the changelist gained a visual thumbnail,
right-sidebar filters (including a custom media-type filter), inline toggles,
and bulk actions. These tests pin the pieces that carry logic — the thumbnail
renderer and the media-type filter — plus the static admin configuration the
features depend on.
"""

import datetime

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.utils import timezone

from website.models import Banner
from website.admin.admin_site import ml_admin_site
from website.admin.banner_admin import BannerAdmin, MediaTypeFilter
from website.tests.base import DatabaseTestCase
from website.tests.test_banner_video_upload import _MediaRootMixin


class BannerAdminThumbnailTests(DatabaseTestCase):
    """BannerAdmin.thumbnail() renders the right cell for each media state."""

    def setUp(self):
        self.admin = BannerAdmin(Banner, ml_admin_site)

    def test_no_media_renders_dash(self):
        banner = Banner.objects.create(title="Empty")
        self.assertIn('—', self.admin.thumbnail(banner))

    def test_video_only_renders_video_indicator(self):
        banner = Banner.objects.create(
            title="Video", video='banner/videos/clip.mp4')
        self.assertIn('video', self.admin.thumbnail(banner).lower())


class BannerMediaTypeFilterTests(DatabaseTestCase):
    """MediaTypeFilter.filter_queryset partitions banners by media."""

    def setUp(self):
        self.image_banner = Banner.objects.create(
            title="Image", image='banner/pic.jpg')
        self.video_banner = Banner.objects.create(
            title="Video", video='banner/videos/clip.mp4')
        self.empty_banner = Banner.objects.create(title="Empty")

    def _filtered(self, value):
        return set(MediaTypeFilter.filter_queryset(Banner.objects.all(), value))

    def test_image_filter(self):
        self.assertEqual(self._filtered('image'), {self.image_banner})

    def test_video_filter(self):
        self.assertEqual(self._filtered('video'), {self.video_banner})

    def test_none_filter(self):
        self.assertEqual(self._filtered('none'), {self.empty_banner})

    def test_no_value_returns_all(self):
        self.assertEqual(
            self._filtered(None),
            {self.image_banner, self.video_banner, self.empty_banner},
        )


class BannerAdminConfigTests(DatabaseTestCase):
    """The list page exposes the search/filter/inline-edit tooling from #1082."""

    def test_changelist_tooling_configured(self):
        admin = BannerAdmin(Banner, ml_admin_site)
        self.assertEqual(admin.date_hierarchy, 'date_added')
        self.assertIn(MediaTypeFilter, admin.list_filter)
        self.assertIn('project__name', admin.search_fields)
        self.assertEqual(set(admin.list_editable), {'landing_page', 'favorite'})
        # list_editable fields must not be the row link, or Django errors.
        self.assertNotIn('title', admin.list_editable)
        self.assertIn('title', admin.list_display_links)


class BannerVideoStatusColumnTests(_MediaRootMixin, DatabaseTestCase):
    """The admin's Video column (also the change form's read-only row)."""

    def test_video_column_shows_size_converting_failed_and_interrupted(self):
        from website.admin.admin_site import ml_admin_site
        from website.admin.banner_admin import BannerAdmin
        admin = BannerAdmin(Banner, ml_admin_site)
        self.assertIn("video_status_column", admin.list_display)

        ready = Banner.objects.create(
            title="Ready", video=default_storage.save("banner/videos/r.mp4",
                                                      ContentFile(b"\x00" * 2_300_000)))
        self.assertEqual(str(admin.video_status_column(ready)), "2.3 MB .mp4")

        big = Banner.objects.create(
            title="Big", video=default_storage.save("banner/videos/big.mov",
                                                    ContentFile(b"\x00" * 12_000_000)))
        self.assertIn("over 10 MB", str(admin.video_status_column(big)))

        pending = self.make_pending()
        self.assertIn("converting", str(admin.video_status_column(pending)))

        pending.video_conversion_started = timezone.now() - datetime.timedelta(hours=1)
        self.assertIn("interrupted", str(admin.video_status_column(pending)))

        failed = Banner.objects.create(title="Failed", video_conversion_error="ffmpeg timed out")
        self.assertIn("conversion failed: ffmpeg timed out",
                      str(admin.video_status_column(failed)))

        self.assertEqual(str(admin.video_status_column(Banner.objects.create(title="None"))), "—")

    def test_change_form_links_original_for_admins_only(self):
        from website.admin.admin_site import ml_admin_site
        from website.admin.banner_admin import BannerAdmin
        admin = BannerAdmin(Banner, ml_admin_site)
        self.assertIn("video_conversion_status", admin.readonly_fields)
        pending = self.make_pending()
        cell = str(admin.video_conversion_status(pending))
        self.assertIn(pending.video_original.url, cell)

    def test_upload_widget_carries_size_limit_for_the_browser_check(self):
        # With ffmpeg; without it the limit is 10 MB (see
        # test_without_ffmpeg_help_text_says_so).
        self.patch_tools(available=True)
        form = self.BannerAdminForm()
        attrs = form.fields["video"].widget.attrs
        self.assertEqual(attrs["data-max-upload-bytes"], str(self.vu.MAX_UPLOAD_BYTES))
        self.assertIn("website/js/banner_video_size_check.js", str(form.media))
