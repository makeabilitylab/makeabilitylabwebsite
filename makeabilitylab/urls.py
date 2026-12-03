"""makeabilitylab URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/1.9/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  url(r'^$', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  url(r'^$', Home.as_view(), name='home')
Including another URLconf
    1. Add an import:  from blog import urls as blog_urls
    2. Import the include() function: from django.conf.urls import url, include
    3. Add a URL to urlpatterns:  url(r'^blog/', include(blog_urls))
"""

# Django 4+ eliminated django.conf.urls import url
# See: https://stackoverflow.com/a/70319607
# from django.conf.urls import include, url

from django.urls import include, re_path, path
from django.contrib import admin
from django.contrib.sitemaps.views import sitemap
from django.conf.urls.static import static
from django.views.static import serve
from django.conf import settings

from website.sitemaps import sitemaps

# Custom error pages (#1190). These MUST be declared in the root URLconf -- Django
# only looks for handler404/handler500 here, not in the app-level website/urls.py.
# They take effect only when DEBUG=False; see website.views.custom_404 for how to
# preview them in local dev.
# https://docs.djangoproject.com/en/5.2/topics/http/views/#customizing-error-views
handler404 = "website.views.custom_404"
handler500 = "website.views.custom_500"

urlpatterns = [

    re_path(r'^admin/', admin.site.urls),

    # Dynamic sitemap (issue #1252), generated from our querysets (see
    # website/sitemaps.py). Declared before the website.urls include so the
    # app's patterns can't shadow it.
    #
    # NOTE: robots.txt is intentionally NOT routed here. On the servers Apache
    # serves the static ./robots.txt from the project checkout and never
    # forwards /robots.txt to Django, so a view here would be dead code. Edit
    # the top-level ./robots.txt to change crawler rules or the Sitemap line.
    path('sitemap.xml', sitemap, {'sitemaps': sitemaps}, name='django.contrib.sitemaps.views.sitemap'),

    # Public read-only REST API (#1268). Declared before the website.urls
    # include so the app's catch-all patterns can't shadow /api/.
    path('api/', include('website.api.urls')),

    #Info on how to route root to website was found here http://stackoverflow.com/questions/7580220/django-urls-howto-map-root-to-app
    re_path(r'', include('website.urls')),
    # re_path(r'^admin/', admin.site.urls),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)

# django-debug-toolbar is a local development tool; see DEBUG_TOOLBAR_ENABLED in
# settings.py. Its URLs are not mounted on the deployed sites.
if settings.DEBUG_TOOLBAR_ENABLED:
    urlpatterns += [path("__debug__/", include("debug_toolbar.urls"))]

# serving media files only on debug mode
if settings.DEBUG:
    urlpatterns += [
        re_path(r'^media/(?P<path>.*)$', serve, {
            'document_root': settings.MEDIA_ROOT
        }),
    ]