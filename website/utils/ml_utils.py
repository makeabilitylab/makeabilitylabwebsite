"""
Hosts general utility functions for Makeability Lab Django website
"""

import random
import difflib
import logging
from urllib.parse import urlparse, parse_qs

# for access to settings variables, see https://docs.djangoproject.com/en/4.0/topics/settings/#using-settings-in-python-code
from django.conf import settings 
from django.utils import timezone
from operator import itemgetter
import website.utils.timeutils as ml_timeutils

from django.utils.text import slugify

# This retrieves a Python logging instance (or creates it)
_logger = logging.getLogger(__name__)

def slugify_max(text, max_length=100):
    """Returns a slugified version of a given text up to a max length"""

    # We first generate the slug using slugify. Then we check if its length is less than 
    # or equal to max_length. If it is, we return the slug as is. If it’s longer, we truncate 
    # it to max_length characters. The rsplit('-', 1)[0] part ensures that we don’t cut off in 
    # the middle of a word
    slug = slugify(text)
    if len(slug) <= max_length:
        return slug
    trimmed_slug = slug[:max_length].rsplit('-', 1)[0]
    return trimmed_slug

def get_school_abbreviated(school_name):
    """Returns the school abbreviation for a given school name.

    The lab's own two schools are special-cased; everything else acronyms
    ("University of Illinois Chicago" -> "UIC"; " of " is dropped first). Names
    that would acronym to a single letter are returned unchanged: not every
    affiliation is a university, and one-word organizations like "Easterseals"
    are far more readable than "E".

    The special cases match the phrase "university of washington/maryland", not
    a bare "washington"/"maryland" substring, which used to hand UW's initials
    to any school with Washington in its name. The generic acronym path happens
    to get those right on its own (Washington State -> WSU, George Washington ->
    GWU, UMD Baltimore County -> UMBC), so they're simply left to it.

    Examples:
        >>> get_school_abbreviated("University of Washington")
        'UW'
        >>> get_school_abbreviated("University of Illinois Chicago")
        'UIC'
        >>> get_school_abbreviated("University of Maryland, Baltimore County")
        'UMBC'
        >>> get_school_abbreviated("Easterseals")
        'Easterseals'
    """
    # Punctuation dropped and whitespace collapsed so the phrase match and the
    # acronym both see "university of maryland baltimore county" whether or not
    # the editor typed the comma.
    school_low = " ".join(school_name.lower().replace(",", " ").split())

    if "university of washington" in school_low:
        return "UW"
    elif "university of maryland" in school_low and "baltimore" not in school_low:
        return "UMD"
    else:
        school_low = school_low.replace(" of ", " ")
        acronym = create_acronym(school_low).upper()
        return acronym if len(acronym) > 1 else school_name

def create_acronym(name):
    """Returns the acronym for a given name"""
    acronym = ""
    for word in name.split():
        acronym += word[0]
    return acronym


# Filler words dropped before acronyming a department name, so "Disability and
# Human Development" abbreviates to DHD rather than DAHD.
_DEPT_ACRONYM_STOPWORDS = {"of", "and", "for", "the", "in", "at"}

def get_department_abbreviated(dept_name):
    """Returns the department abbreviation for a given department name.

    The lab's common departments are special-cased; anything else acronyms with
    filler words dropped, and names that would acronym to a single letter are
    returned unchanged. This mirrors get_school_abbreviated, and for the same
    reason: not every affiliation is a university, so the unit within it may be
    an arbitrary phrase. (It used to return the first five characters, which
    turned "National Center for Mobility Management" into "Natio" and
    "Psychology" into "Psych".)

    Examples:
        >>> get_department_abbreviated("Computer Science & Engineering")
        'CSE'
        >>> get_department_abbreviated("Disability and Human Development")
        'DHD'
        >>> get_department_abbreviated("Psychology")
        'Psychology'
    """
    if not dept_name:
        return ""

    dept_low = dept_name.lower()

    if ("computer science" in dept_low and "engineering" in dept_low) or \
        "allen school" in dept_low:
        return 'CSE'
    elif "computer science" in dept_low:
        return 'CS'
    elif 'computer engineering' in dept_low:
        return 'CprE'
    elif "information" in dept_low or "ischool" in dept_low:
        return 'iSchool'
    elif "hcde" in dept_low or ("human centered design" in dept_low and "engineering" in dept_low) or \
        "human-centered design" in dept_low:
        return 'HCDE'
    elif "building science" in dept_low:
        return 'BuildSci'
    elif "architecture" in dept_low:
        return 'Arch'
    elif "bioengineering" in dept_low:
        return 'BioE'
    elif "mech" in dept_low:
        return 'MechE'
    elif "electrical" in dept_low:
        return "EE"
    elif "mhci" in dept_low or "hci+d" in dept_low or "hcid" in dept_low:
        return "MHCI+D"
    else:
        words = [w for w in dept_low.replace("&", " ").replace(",", " ").split()
                 if w not in _DEPT_ACRONYM_STOPWORDS]
        acronym = "".join(word[0] for word in words).upper()
        return acronym if len(acronym) > 1 else dept_name

def _get_youtube_id(video_url):
    """Extract the YouTube video id from the common URL forms.

    Handles ``youtu.be/<id>``, ``youtube.com/watch?v=<id>``,
    ``youtube.com/embed/<id>`` and ``youtube.com/shorts/<id>``. Any extra query
    string is ignored — notably the ``?si=...`` share-tracking token YouTube now
    appends to "Share" links, which used to collide with our own ``?showinfo=``
    params and produce a malformed ``...?si=x?showinfo=0`` URL (an SEO bug, since
    the broken embed renders nothing). Returns None if no id can be found.

    >>> _get_youtube_id("https://youtu.be/i0IDbHGir-8?si=abc123")
    'i0IDbHGir-8'
    >>> _get_youtube_id("https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    'dQw4w9WgXcQ'
    """
    parsed = urlparse(video_url)
    if 'youtu.be' in parsed.netloc:
        return parsed.path.lstrip('/').split('/')[0] or None
    query = parse_qs(parsed.query)
    if 'v' in query:
        return query['v'][0]
    parts = [segment for segment in parsed.path.split('/') if segment]
    if len(parts) >= 2 and parts[0] in ('embed', 'shorts', 'v'):
        return parts[1]
    return None


def get_video_embed(video_url):
    """Returns proper embed code for a video url"""

    if 'youtu.be' in video_url or 'youtube.com' in video_url:
        # Rebuild the embed URL from the bare video id so any existing query
        # string (e.g. YouTube's ?si=... share token) can't collide with our
        # params. See https://developers.google.com/youtube/youtube_player_demo
        # for the parameter reference.
        video_id = _get_youtube_id(video_url)
        if video_id is None:
            return "unknown video service for '{}'".format(video_url)
        return "https://youtube.com/embed/{}?showinfo=0&iv_load_policy=3".format(video_id)
    elif 'vimeo' in video_url:
        # https://player.vimeo.com/video/164630179 (drop any trailing query string)
        vimeo_video_id = urlparse(video_url).path.rstrip('/').rsplit('/', 1)[-1]
        return "https://player.vimeo.com/video/" + vimeo_video_id
    else:
        return "unknown video service for '{}'".format(video_url)

def filter_incomplete_projects(projects):
    '''
    Filters out projects that don't have thumbnails, publications, an about information
    '''
    filtered = list()
    for project in projects:
        # I tested this and if project.about or project.gallery_image are not set,
        # they will be interpreted as False by Python
        if project.has_publication() and project.about and project.gallery_image:
            filtered.append(project)

    return filtered

def sort_projects_by_most_recent_pub(projects, include_projects_with_no_artifacts=False):
    """Sorts projects by most recent publications"""
    return sort_projects_by_most_recent_artifact(projects, include_projects_with_no_artifacts,
                                                 only_look_at_pubs=True)

def sort_projects_by_most_recent_artifact(projects, include_projects_with_no_artifacts=False,
                                          only_look_at_pubs=True):
    """Sorts projects by most recent artifact
    :return: a sorted list of projects by most recent artifact date"""
    # print(projects)
    sorted_projects = list()
    for project in projects:

        # most_recent_artifact is a tuple of (date, artifact)
        most_recent_artifact = project.get_most_recent_artifact()

        # get most recent pub. use this instead
        if only_look_at_pubs:
            most_recent_pub = project.get_most_recent_publication()
            if most_recent_pub is not None:
                most_recent_artifact = (most_recent_pub.date, most_recent_pub)
            else:
                most_recent_artifact = None

        # _logger.debug("The most recent artifact: ", str(most_recent_artifact))
        if most_recent_artifact is not None:
            project_date_tuple = (project, most_recent_artifact[0])
            sorted_projects.append(project_date_tuple)
        elif include_projects_with_no_artifacts and project.start_date is not None:
            sorted_projects.append((project, project.start_date))

    # sort the artifacts by date
    sorted_projects = sorted(sorted_projects, key=itemgetter(1), reverse=True)

    ordered_projects = []
    if len(sorted_projects) > 0:
        ordered_projects, temp = zip(*sorted_projects)

    return ordered_projects

def clean_forum_name(forum_name):
    """Cleans the forum name by removing 'Proceedings of' and trailing year"""
    forum_name = ml_timeutils.remove_trailing_year(forum_name)

    # Remove 'Proceedings of' from the beginning of the forum name
    search_phrase = "Proceedings of"
    pos = forum_name.lower().find(search_phrase.lower())
    return forum_name[pos + len(search_phrase):].lstrip() if pos != -1 else forum_name

def get_closest_match(query, choices, cutoff=0.8):
    """
    Finds the closest match to a given query from a list of choices using a similarity cutoff.
    Args:
        query (str): The string to match against the choices.
        choices (list of str): A list of strings to search for the closest match.
        cutoff (float, optional): A float between 0 and 1 representing the similarity threshold. 
                                  Defaults to 0.8.
    Returns:
        str or None: The closest matching string from the choices if a match is found, otherwise None.
    """
    
    closest_match_array = difflib.get_close_matches(query, choices, n=13, cutoff=cutoff)
    _logger.debug(f"Closest matches to {query} are {closest_match_array}")

    closest_match = None
    if closest_match_array:
        closest_match = closest_match_array[0]
    
    return closest_match

##### BANNER HELPER FUNCTIONS ######
# All of these functions were written by Lee Stearns
def weighted_choice(choices):
    total = sum(w for c, w in choices)
    r = random.uniform(0, total)
    upto = 0
    for c, w in choices:
        if upto + w >= r:
            return c
        upto += w
    # assert False, "Shouldn't get here"
    return choices[0][0]

def choose_banners_helper(banners, count):
    banner_weights = []
    total_weight = 0
    for banner in banners:
        elapsed = (timezone.localdate() - banner.date_added).days / 31.0
        if elapsed <= 0:
            elapsed = 1.0 / 31.0
        weight = 1.0 + 1.0 / elapsed
        banner_weights.append((banner, weight))
        total_weight += weight
    for i in range(0, len(banner_weights)):
        banner_weights[i] = (banner_weights[i][0], banner_weights[i][1] / total_weight)

    selected_banners = []
    for i in range(0, count):
        if len(selected_banners) == len(banners):
            break
        banner = weighted_choice(banner_weights)
        selected_banners.append(banner)
        index = [y[0] for y in banner_weights].index(banner)
        total_weight -= banner_weights[index][1]
        del banner_weights[index]
        if len(banner_weights) == 0:
            break
        for i in range(0, len(banner_weights)):
            banner_weights[i] = (banner_weights[i][0], banner_weights[i][1] / total_weight)

    return selected_banners


def choose_banners(banners):
    favorite_banners = []
    other_banners = []
    for banner in banners:
        if banner.favorite == True:
            favorite_banners.append(banner)
        else:
            other_banners.append(banner)

    selected_banners = choose_banners_helper(favorite_banners, settings.MAX_BANNERS)
    if len(selected_banners) < settings.MAX_BANNERS:
        temp = choose_banners_helper(other_banners, settings.MAX_BANNERS - len(selected_banners))
        for banner in temp:
            selected_banners.append(banner)

    return selected_banners