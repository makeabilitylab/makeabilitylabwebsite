from django.conf import settings # for access to settings variables, see https://docs.djangoproject.com/en/4.0/topics/settings/#using-settings-in-python-code
from website.models import Project, Position, ProjectRole, Grant, ProjectAlias
from website.models.project_role import LeadProjectRoleTypes
from website.models.position import MemberClassification
import website.utils.ml_utils as ml_utils
from website.utils.metadata import meta_description
from django.urls import reverse
from django.shortcuts import render, redirect
from operator import attrgetter
from django.template.loader import render_to_string
from django.http import HttpResponse, Http404
from django.utils.cache import add_never_cache_headers

from django.db.models import Q, F

# For logging
import time
import logging


# This retrieves a Python logging instance (or creates it)
_logger = logging.getLogger(__name__)

# The one 404 message for a project slug that is not shown (unknown, private,
# or retired from a private project). Keep it identical; a test pins it.
_PROJECT_NOT_FOUND = "Project not found"

def redirect_project(request, project_name):
    """
    Redirects the project to a url with /project/
    """
    response = redirect('/project/' + project_name)
    return response

def project(request, project_name):
    """
    This is the view for *individual* project pages rather than the project page gallery
    """
    func_start_time = time.perf_counter()
    _logger.debug(f"Starting views/project {project_name} at {func_start_time:0.4f}")

    # Read the user here, on every path, so that every not-found response
    # carries the same headers. Do not move this into the branches below.
    is_staff = request.user.is_staff

    # Resolve the slug to a live project. On a miss, fall back to the retired-slug
    # table (ProjectAlias) and 301-redirect renamed projects to their current URL
    # (#944) rather than 404ing. A live project always wins over an alias.
    try:
        project = Project.objects.get(short_name__iexact=project_name)
    except Project.DoesNotExist:
        alias = (ProjectAlias.objects
                 .filter(slug__iexact=project_name)
                 .select_related('project')
                 .first())
        # Redirect only where the target is viewable: a public project, or any
        # project for staff (who can preview private ones, #1300). Otherwise the
        # retired slug is handled like an unknown one.
        if alias and (alias.project.is_visible or is_staff):
            # Permanent redirect so search engines consolidate the old URL onto the
            # canonical singular /project/<short_name>/ (reverse resolves to it).
            # A staff-only redirect to a private project is temporary and
            # uncacheable, so a browser can't replay it after logout.
            if alias.project.is_visible:
                return redirect(reverse('website:project', args=[alias.project.short_name]),
                                permanent=True)
            response = redirect(reverse('website:project', args=[alias.project.short_name]))
            add_never_cache_headers(response)
            return response
        raise Http404(_PROJECT_NOT_FOUND)
    except Project.MultipleObjectsReturned:
        # short_name uniqueness is enforced case-insensitively in Project.clean()
        # (#1156), so this should be unreachable. Fail with a clean 404 rather than
        # a 500 if duplicate slugs ever recur; the fix is to de-dupe the data.
        _logger.error(
            f"Multiple projects share short_name={project_name!r} (case-insensitively) — "
            f"slug uniqueness is broken. Returning 404.")
        raise Http404("No unique project matches the given query.")

    # Private projects (is_visible False/None) are hidden from the public but
    # remain previewable by logged-in staff so they can build a project before
    # going live (#1300). Same 404 as an unknown slug (see _PROJECT_NOT_FOUND).
    if not project.is_visible and not is_staff:
        raise Http404(_PROJECT_NOT_FOUND)

    all_banners = project.banner_set.displayable()  # see Banner.objects.displayable (#1468)
    displayed_banners = ml_utils.choose_banners(all_banners)

    publications = (project.publication_set
                    .prefetch_related('authors', 'projects', 'keywords')
                    .order_by('-date'))
    videos = (project.videos
              .select_related('publication')
              .prefetch_related('projects')
              .order_by('-date'))
    talks = (project.talk_set
             .select_related('video')
             .prefetch_related('authors', 'publication_set', 'projects')
             .order_by('-date'))
    news = project.news_set.order_by('-date')
    photos = project.photo_set.all()
    num_contributors = project.get_contributor_count()
    sponsors = project.get_sponsors()
    code_repo_url = project.get_featured_code_repo_url()
    featured_video = project.get_featured_video()
    has_videos_beyond_featured_video = (project.videos.exclude(id=featured_video.id).exists() 
        if featured_video else project.videos.exists())

    _logger.debug(f"Project sponsorship: {sponsors}")
    _logger.debug(f"Project grants: {Grant.objects.filter(projects__in=[project])}")
    _logger.debug(f"The featured video: {featured_video}. Has videos beyond featured? {has_videos_beyond_featured_video}")
    _logger.debug(f"The featured project code repo: {code_repo_url}")
    _logger.debug(f"The data url: {project.data_url}")
    _logger.debug(f"The project start date: {project.start_date} and end date: {project.end_date}")
    
    # Get PIs, Co-PIs, and lead graduate students for this project
    project_leadership = project.get_project_leadership()
    _logger.debug(f"The project leadership for {project_name}: {project_leadership}")

    # Flat, de-duplicated, seniority-ordered lead lists for the mobile "Team"
    # list (#1271). The desktop sidebar still renders each lead group separately;
    # these convenience lists let the mobile template show current leads inline
    # and collapse former leads into a <details> without per-group logic. Order
    # within each list mirrors the sidebar: PIs → Co-PIs → research scientists →
    # postdocs → student leads. Each role carries a short inline label.
    _lead_labels = {
        LeadProjectRoleTypes.PI: 'PI',
        LeadProjectRoleTypes.CO_PI: 'Co-PI',
    }
    _active_lead_groups = ('active_PIs', 'active_CoPIs',
                           'active_research_scientist_leads',
                           'active_postdoc_leads', 'active_student_leads')
    _inactive_lead_groups = ('inactive_PIs', 'inactive_CoPIs',
                             'inactive_research_scientist_leads',
                             'inactive_postdoc_leads', 'inactive_student_leads')

    def _flatten_leads(group_keys, seen):
        leads = []
        for _key in group_keys:
            for _role in project_leadership[_key]:
                if _role.person_id in seen:
                    continue
                seen.add(_role.person_id)
                # Transient attribute read by the mobile team snippet; not persisted.
                _role.mobile_role_label = _lead_labels.get(_role.lead_project_role, 'Lead')
                leads.append(_role)
        return leads

    _seen_lead_person_ids = set()
    project_leads_current = _flatten_leads(_active_lead_groups, _seen_lead_person_ids)
    # Former leads are collapsed behind the "+N former" disclosure on mobile.
    project_leads_former = _flatten_leads(_inactive_lead_groups, _seen_lead_person_ids)

    # Query for related projects. Limit to top 5
    # Get all candidates first
    related_project_candidates = project.get_related_projects_by_umbrella(match_all_umbrellas=True)
    
    # The model method already leaves out projects that aren't publicly visible
    # (#1300); also require a thumbnail, since the related-project cards render
    # gallery_image.
    related_projects = [p for p in related_project_candidates if p.gallery_image][:5]

    # related_projects_by_pub = project.get_related_projects_by_pub()
    # _logger.debug(f"Related projects by publication: {related_projects_by_pub}")

    context = {'banners': displayed_banners,
               'project': project,
               'publications': publications,
               'talks': talks,
               'videos': videos,
               'news': news,
               'photos': photos,
               'sponsors': sponsors,
               'featured_code_repo_url': code_repo_url,
               'featured_video': featured_video,
               'website': project.website,
               'data_url': project.data_url,
               'num_contributors': num_contributors,
               'date_str' : project.get_project_dates_str(),
               'active_PIs': project_leadership['active_PIs'],
               'inactive_PIs': project_leadership['inactive_PIs'],
               'active_CoPIs': project_leadership['active_CoPIs'],
               'inactive_CoPIs': project_leadership['inactive_CoPIs'],
               'inactive_PIsAndCoPIs': project_leadership['inactive_PIsAndCoPIs'],
               'active_student_leads': project_leadership["active_student_leads"],
               'inactive_student_leads': project_leadership["inactive_student_leads"],
               'active_postdoc_leads': project_leadership["active_postdoc_leads"],
               'active_research_scientist_leads': project_leadership["active_research_scientist_leads"],
               'project_leads_current': project_leads_current,
               'project_leads_former': project_leads_former,
               'related_projects': related_projects,
               'has_videos_beyond_featured_video': has_videos_beyond_featured_video,
               'debug': settings.DEBUG}

    # Per-page SEO / social metadata (see base.html + #1142/#1236/#1324). Build
    # the canonical with reverse('project', ...) so it's byte-for-byte identical
    # to the URL the sitemap advertises (website/sitemaps.py uses the same
    # reverse) — that resolves to /project/<short_name>/, collapsing the
    # /projects/ alias to one indexable URL.
    context['page_meta'] = {
        'title': project.name,
        # Prefer the one-line summary; fall back to the (HTML) About text,
        # stripped + truncated. Gives summary-less projects a distinct
        # description instead of the generic lab boilerplate (#1142/#1324).
        'description': meta_description(project.summary or project.about),
        'canonical_path': reverse('website:project', args=[project.short_name]),
    }

    context['view_prep_time'] = time.perf_counter() - func_start_time
    _logger.debug(f"Setup view for '{project.name}' (sans render) in {context['view_prep_time']:0.4f} seconds")

    # Render is a Django helper function. It combines a given template—in this case project.html—with
    # a context dictionary and returns an HttpResponse object with that rendered text.
    # See: https://docs.djangoproject.com/en/4.0/topics/http/shortcuts/#render
    render_response = render(request, 'website/project.html', context)
    if not project.is_visible:
        # Only staff get here (see the check above): keep the preview of a
        # private project out of every cache.
        add_never_cache_headers(render_response)

    func_end_time = time.perf_counter()
    _logger.debug(f"Prepared '{project.name}' in {func_end_time - func_start_time:0.4f} seconds")

    return render_response