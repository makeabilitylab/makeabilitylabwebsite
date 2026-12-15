#!/usr/bin/env python
# -*- coding:utf-8 -*-

""" Custom context processors that allows us to pass variables to every view
    See: https://docs.djangoproject.com/en/2.0/ref/templates/api/#subclassing-context-requestcontext
         https://stackoverflow.com/questions/2893724/creating-my-own-context-processor-in-django
         https://stackoverflow.com/questions/36093221/how-to-put-variable-from-database-into-base-html-template
"""

from .models import News
from django.conf import settings

def recent_news(request):
    """ context processors returning recent news """
    news_items_num = 3  # Defines the number of news items that will be selected
    news_items = News.objects.order_by('-date')[:news_items_num]

    return { 'recent_news': news_items, }

def google_analytics(request):
    """Set ``GOOGLE_ANALYTICS_ENABLED``: True on the production site only.

    ``base.html`` loads the Google Analytics tag only when this is True, so
    the test site, local dev and CI never send page views to the production
    property. It used to key on Django's ``debug`` variable, which left a
    server out only while it ran with DEBUG on; both servers now run with
    DEBUG off (``resolve_debug`` in settings.py), so it keys on ``DJANGO_ENV``.
    Tests: ``website/tests/test_google_analytics.py``.
    """
    return {'GOOGLE_ANALYTICS_ENABLED': getattr(settings, 'DJANGO_ENV', None) == 'PROD'}

def admin_version_info(request):
    """
    Make version and debug info available to all templates.
    
    This is used by the admin interface to display the current
    website version in the header and show a debug indicator.

    LOG_TO_FILE / LOG_FILE (#1283) let the admin dashboard warn when the LOGGING
    file handler degraded to a NullHandler — i.e. this server is writing no logs
    at all. We have no console access on -test/prod, so the dashboard callout and
    the /version.json 'log_to_file' field are the only ways to notice.

    Returns:
        dict: Context variables for ML_WEBSITE_VERSION, DEBUG, and logging health.
    """
    return {
        'ML_WEBSITE_VERSION': settings.ML_WEBSITE_VERSION,
        'ML_WEBSITE_VERSION_DESCRIPTION': settings.ML_WEBSITE_VERSION_DESCRIPTION,
        'DEBUG': settings.DEBUG,
        'LOG_TO_FILE': settings.LOG_TO_FILE,
        'LOG_FILE': settings.LOG_FILE,
        # "on", or "off: <why>" -- drives a superuser-only dashboard warning.
        'LOGIN_THROTTLE': settings.LOGIN_THROTTLE,
    }