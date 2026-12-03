# Django 4+ removed django.conf.urls.url()
# https://stackoverflow.com/a/70319607
# from django.conf.urls import url
import os

from django.urls import re_path, path
from django.views.static import serve
from django.conf import settings

from . import views

# Need to import admin because we now have "lazy" loading where
# we try to go to a project page if someone puts http://makeabilitylab.cs.uw.edu/soundwatch
# then website will try to load http://makeabilitylab.cs.uw.edu/project/soundwatch 
from django.contrib import admin

app_name = "website"
urlpatterns = [
    # Matches the URL starting with "admin/" and routes it to the Django admin site.
    # re_path(r"^admin/", admin.site.urls),

    # Matches the root URL (i.e., the homepage) and routes it to the `index` view.
    re_path(r'^$', views.index, name='index'),

    # Matches the URL "people/" and routes it to the `people` view.
    re_path(r'^people/$', views.people, name='people'),

    # Matches URLs like "member/123/" where 123 is a numeric member ID, and routes it 
    # to the `member` view.
    # re_path(r'^member/(?P<member_id>[0-9]+)/$', views.member, name='member'),
    path('member/<int:member_id>/', views.member, name='member_by_id'),

    # Matches URLs like "member/john-doe/" where "john-doe" is a member ID consisting of
    # lowercase letters and hyphens, and routes it to the `member` view.
    # re_path(r'^member/(?P<member_id>[-a-z]+)/$', views.member, name='member'),
    path('member/<str:member_name>/', views.member, name='member_by_name'),

    # AJAX endpoint backing the per-section "See more" controls on a member page
    # (#1110). Keyed by numeric pk (the page already knows person.id), so it does
    # not collide with the single-segment member_by_name route above. Returns the
    # next batch of the given artifact_type (projects/publications/videos/talks)
    # as rendered HTML. See website/views/member.py::member_artifacts.
    path('member/<int:member_id>/artifacts/<str:artifact_type>/',
         views.member_artifacts, name='member_artifacts'),

    # Matches the URL "publications/" and routes it to the `publications` view.
    re_path(r'^publications/$', views.publications, name='publications'),

    re_path(r'^awards/$', views.awards, name='awards'),

    # Matches the URL "projects/" and routes it to the `project_listing` view.
    re_path(r'^projects/$', views.project_listing, name='projects'),

    # Matches URLs like "projects/project-name/" where "project-name" consists of letters, hyphens, 
    # and spaces, and routes it to the `project` view.
    re_path(r'^projects/(?P<project_name>[a-zA-Z\- ]+)/$', views.project, name='project'),

    # Matches URLs like "project/project-name/" where "project-name" consists of letters, hyphens, 
    # and spaces, and routes it to the `project` view.
    re_path(r'^project/(?P<project_name>[a-zA-Z\- ]+)/$', views.project, name='project'),

    # Machine-readable build/version info as JSON (#1366). Lets us confirm what
    # code a server is actually running (version + git_sha + built_at) without
    # scraping the HTML comment in base.html. Both /version/ and /version.json
    # hit the same view; the view sets Cache-Control: no-store.
    path('version/', views.version, name='version'),
    path('version.json', views.version, name='version_json'),

    # Matches the URL "news/" and routes it to the `news_listing` view.
    re_path(r'^news/$', views.news_listing, name='news_listing'),

    # Matches the URL "view-project-people/" and routes it to the `view_project_people` view.
    path('view-project-people/', views.view_project_people, name='view_project_people'),

    # Serve publication thumbnail images (easy-thumbnails output under
    # publications/images/) directly from Django, including in production.
    #
    # Why this is needed (issue #1173): prod Apache proxies ALL of
    # /media/publications/ to Django so serve_pdf below can fuzzy-match renamed
    # PDF links. That proxy scope also captures /media/publications/images/*,
    # but in production (DEBUG=False) Django otherwise serves no media — static()
    # returns [] and the debug-only media route is off — so every thumbnail 404'd
    # even though the files were on disk. This route makes Django self-sufficient
    # for the images subtree regardless of how Apache is configured. Must precede
    # the serve_pdf pattern (serve_pdf's [^/]+ wouldn't match the extra path
    # segment anyway, but keep the more specific route first for clarity).
    re_path(r'^media/publications/images/(?P<path>.+)$', serve,
            {'document_root': os.path.join(settings.MEDIA_ROOT, 'publications', 'images')},
            name='serve_publication_image'),

    # Matches URLs like "media/publications/filename.pdf" where "filename.pdf" can be any string,
    # and routes it to the `serve_pdf` view.
    # serve_pdf uses fuzzy matching to find the closest matching filename (within a threshold)
    # Match files directly in the "publications" path
    # re_path(r'^media/publications/(?P<filename>[^/]+)$', views.serve_pdf, name='serve_pdf'),
    re_path(r'^media/publications/([^/]+)$', views.serve_pdf, name='serve_pdf'),
    # re_path(r'^media/publications/(?P<filename>.+)$', views.serve_pdf, name='serve_pdf'),
    # path('media/publications/<path:filename>', views.serve_pdf, name='serve_pdf'),

    # Staff-only image upload popup for the News rich-text editor (issue #1269),
    # wired to django-prose-editor's Figure `pickerUrl`. Declared BEFORE the
    # `news/<slug:slug>/` route below so the slug pattern can't swallow it.
    path('news/upload-image/', views.news_image_upload, name='news_image_upload'),

    # Matches URLs like "news/123/" where 123 is a numeric news ID, and routes it to the `news_item` view.
    path('news/<int:id>/', views.news_item, name='news_item_by_id'),

    # Matches URLs like "news/some-slug/" where "some-slug" is a slug, and routes it to the `news_item` view.
    path('news/<slug:slug>/', views.news_item, name='news_item_by_slug'),

    # Matches URLs like "project-name/" where "project-name" consists of letters, hyphens, and spaces, 
    # and routes it to the `redirect_project` view.
    # This is a catch-all pattern that should be placed at the end to avoid catching other patterns.
    # For example, http://makeabilitylab.cs.uw.edu/soundwatch will go to
    # http://makeabilitylab.cs.uw.edu/project/soundwatch 
    # re_path(r'(?P<project_name>[a-zA-Z\- ]+)/$', views.redirect_project, name='project'),
]

# Local-dev only (#1190): the real 404/500 pages render only when DEBUG=False,
# but DEBUG=False also stops runserver from serving static files, so the page's
# CSS/JS break -- which is exactly what derailed the earlier attempts. These
# preview routes let you view the error pages at a normal URL with DEBUG=True
# (static files intact). They are registered ONLY when DEBUG is on, so they can
# never appear in production. The handler wiring itself is covered by tests.
if settings.DEBUG:
    urlpatterns += [
        path('404-preview/', views.preview_404, name='custom_404_preview'),
        path('500-preview/', views.preview_500, name='custom_500_preview'),
    ]

# No format_suffix_patterns() here: these are HTML pages, not API endpoints.
# Wrapping them added a ".<ext>" variant of every route ("/" became "/.env")
# that called the view with a format= argument it does not accept, i.e. a 500.
# The API (website/api/urls.py) gets suffixes from its DRF router.
