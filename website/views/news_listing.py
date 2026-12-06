from django.conf import settings # for access to settings variables, see https://docs.djangoproject.com/en/4.0/topics/settings/#using-settings-in-python-code
from website.models import News
import datetime
import website.utils.ml_utils as ml_utils 
from django.shortcuts import render
from django.core.paginator import Paginator

# For logging
import time
import logging

# This retrieves a Python logging instance (or creates it)
_logger = logging.getLogger(__name__)

# How many news cards one listing page shows.
NEWS_ITEMS_PER_PAGE = 12


def news_listing(request):
    """
    The news listing page: all news items in reverse chronological order,
    NEWS_ITEMS_PER_PAGE to a page.

    The pager shows a window of pages rather than every page (#1486). The
    context's ``page_range`` is Django's elided range around the current page,
    e.g. on page 8 of 28: ``[1, '…', 6, 7, 8, 9, 10, '…', 28]``. It is built
    here because a template cannot pass arguments to
    ``get_elided_page_range``. At most 9 entries for any page count; 6 pages
    or fewer are listed in full.

    ``?page=`` falls back as ``Paginator.get_page`` does: a non-integer gives
    page 1, an out-of-range number gives the last page.
    """

    func_start_time = time.perf_counter()
    _logger.debug(f"Starting views/news_listing at {func_start_time:0.4f}")
    
    # select_related('author') folds the author lookup into the list
    # query, avoiding the per-row N+1 from news_listing.html's
    # {% url 'website:member_by_name' news_item.author.url_name %} access.
    news_list = News.objects.select_related('author').all()

    paginator = Paginator(news_list, NEWS_ITEMS_PER_PAGE)
    news = paginator.get_page(request.GET.get('page', 1))
    page_range = list(paginator.get_elided_page_range(
        news.number, on_each_side=2, on_ends=1))

    context = {'news': news,
               'page_range': page_range,
               'debug': settings.DEBUG,
               'navbar_white': True}
    
    

    # Render is a Django helper function. It combines a given template—in this case news-listing.html—with
    # a context dictionary and returns an HttpResponse object with that rendered text.
    # See: https://docs.djangoproject.com/en/4.0/topics/http/shortcuts/#render
    # Per-page SEO / social metadata (see base.html). #1142/#1324.
    context['page_meta'] = {
        'title': 'News',
        'description': "News from the Makeability Lab — new papers, awards, lab "
                       "members, and project milestones in HCI and accessibility "
                       "at the University of Washington.",
    }

    render_func_start_time = time.perf_counter()
    render_response = render(request, 'website/news_listing.html', context)
    render_func_end_time = time.perf_counter()
    _logger.debug(f"Took {render_func_end_time - render_func_start_time:0.4f} seconds to create render_response")

    func_end_time = time.perf_counter()
    _logger.debug(f"Prepared views/news_listing in {func_end_time - func_start_time:0.4f} seconds")
    context['render_time'] = func_end_time - func_start_time

    return render_response