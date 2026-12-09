from django.db import models
from django.db.models import Max, Min
from django.db.models import F, ExpressionWrapper, fields, Sum, Q, Value
from django.db.models.functions import Coalesce, Greatest
from django.db.models import OuterRef, Subquery
from django.conf import settings
from django.core.exceptions import ValidationError

from image_cropping import ImageRatioField
from website.utils.upload_validators import validate_image_upload
from website.utils.html_sanitize import sanitize_rich_text

from datetime import timedelta
from django.utils import timezone

from .sponsor import Sponsor
from .project_umbrella import ProjectUmbrella
from .project_role import ProjectRole
from .project_role import LeadProjectRoleTypes
from .keyword import Keyword
from .publication import Publication
from .talk import Talk
from .video import Video
from .person import Person

import logging # for logging

# This retrieves a Python logging instance (or creates it)
_logger = logging.getLogger(__name__)

import os

PROJECT_THUMBNAIL_SIZE = (500, 300) # 15 : 9 aspect ratio

# A project with no end_date and no activity for more than this many days is
# shown as "Past" (#1473), while settings.PROJECT_INACTIVITY_PAST_ENABLED is on
# (see inactivity_past_enabled()). Activity = newest publication/talk/poster/
# video/tagged news item, or start_date. See Project.is_past().
INACTIVE_AFTER_DAYS = 365

# Reverse relations whose newest ``date`` counts as project activity. Each is a
# lookup path from Project, used in a per-relation subquery (one subquery per
# relation, rather than joining all five at once and multiplying rows).
ACTIVITY_DATE_LOOKUPS = (
    'publication__date',
    'talk__date',
    'poster__date',
    'videos__date',
    'news__date',
)


def inactivity_past_enabled():
    """
    True when the inactivity rule decides a project's displayed status (#1473).

    Reads ``settings.PROJECT_INACTIVITY_PAST_ENABLED`` (off by default; set by
    the ``ML_PROJECT_INACTIVITY_PAST_ENABLED`` environment variable). When off,
    Past means only "explicit end_date has passed", and the Data Health check
    "Projects past by inactivity" lists the projects that *would* go Past, so an
    editor can tick "Keep active" before the rule is switched on. Read at call
    time so tests can use ``override_settings``.
    """
    return bool(getattr(settings, 'PROJECT_INACTIVITY_PAST_ENABLED', False))


class ProjectQuerySet(models.QuerySet):
    """
    Querysets for the derived Active/Past project status (#1473).

    The status is computed, never stored, so it changes by itself as time
    passes. ``active()`` / ``past()`` mirror ``Project.is_past()`` exactly
    (pinned by tests/test_project_activity.py), with the inactivity rule
    applied only while ``inactivity_past_enabled()``.

    Pass ``today`` when the caller has already read the clock, so a page that
    calls both ``active()`` and ``past()`` can't put a project in both
    sections across midnight.

    Usage::

        today = timezone.localdate()
        Project.objects.filter(is_visible=True).active(today=today)
        Project.objects.past(today=today)
        Project.objects.inactive()  # the inactivity rule alone, flag or not
    """

    def with_activity(self):
        """
        Annotate ``last_activity_date``: the latest of the newest related
        artifact/news date and ``start_date`` (NULL when there's no signal).
        Postgres GREATEST ignores NULLs, so missing relations don't blank it.
        Idempotent, so active()/past() can be chained onto an annotated queryset.
        """
        if 'last_activity_date' in self.query.annotations:
            return self
        subqueries = [
            Subquery(Project.objects.filter(pk=OuterRef('pk'))
                     .annotate(newest=Max(lookup)).values('newest')[:1],
                     output_field=models.DateField())
            for lookup in ACTIVITY_DATE_LOOKUPS
        ]
        return self.annotate(last_activity_date=Greatest(
            *subqueries, F('start_date'), output_field=models.DateField()))

    @staticmethod
    def _cutoff(today):
        return today - timedelta(days=INACTIVE_AFTER_DAYS)

    def _inactive_q(self, today):
        """No end_date, not keep_active, and last activity before the cutoff."""
        return Q(end_date__isnull=True, keep_active=False,
                 last_activity_date__lt=self._cutoff(today))

    def inactive(self, today=None):
        """
        Projects that the inactivity rule makes Past, whether or not the rule is
        enabled: no end_date, not keep_active, last activity more than
        INACTIVE_AFTER_DAYS ago. While the rule is off these are the projects
        that *would* go Past (the Data Health review list).
        """
        today = today or timezone.localdate()
        return self.with_activity().filter(self._inactive_q(today))

    def past(self, today=None):
        """Projects with a passed end_date, or (rule enabled) inactive > 365 days."""
        today = today or timezone.localdate()
        if not inactivity_past_enabled():
            return self.filter(end_date__lt=today)
        return self.with_activity().filter(Q(end_date__lt=today) | self._inactive_q(today))

    def active(self, today=None):
        """Everything that is not past (see past())."""
        today = today or timezone.localdate()
        not_ended = Q(end_date__isnull=True) | Q(end_date__gte=today)
        if not inactivity_past_enabled():
            return self.filter(not_ended)
        return self.with_activity().filter(
            Q(end_date__gte=today)
            | (Q(end_date__isnull=True)
               & (Q(keep_active=True)
                  | Q(last_activity_date__isnull=True)
                  | Q(last_activity_date__gte=self._cutoff(today)))))


class Project(models.Model):
    UPLOAD_DIR = 'projects/' # relative path
    IMAGE_DIR = os.path.join(UPLOAD_DIR, 'images/') # relative path

    @staticmethod  # use as decorator
    def get_thumbnail_size_as_str():
        return f"{PROJECT_THUMBNAIL_SIZE[0]}x{PROJECT_THUMBNAIL_SIZE[1]}"
    
    name = models.CharField(max_length=255)
    name.help_text = ("Full project name, shown as the title on the project page and as the "
                      "heading on cards (e.g., \"Project Sidewalk\").")

    # Optional short label for compact UI (publication/talk/video cards). Falls
    # back to `name` via get_display_short_name() when left blank (#1156). This is
    # a *display* name, distinct from `short_name` (the URL slug) below.
    display_short_name = models.CharField(max_length=255, blank=True, null=True)
    display_short_name.help_text = ("Optional short label shown in compact places like publication, "
                                    "talk, and video cards (e.g., \"Sidewalk\"). Leave blank to use "
                                    "the full name.")

    # Short name is used for urls, and should be name.lower().replace(" ", "")
    short_name = models.CharField(max_length=255)
    short_name.help_text = ("URL slug only — lowercase, no spaces (e.g., \"projectsidewalk\"). "
                            "Used in the project's web address, not shown to readers.")

    # is_visible is the single source of truth for whether a project appears
    # publicly (gallery, landing page, member pages, and as links from
    # pub/talk/video/award snippets). See issue #1300. This replaces the old
    # "has a thumbnail AND a publication" heuristic that was duplicated across
    # views and templates.
    #
    # The field is intentionally nullable with no DB default:
    #   - New projects start PRIVATE: Project.save() sets is_visible=False when
    #     creating a project that hasn't set it explicitly (see save()).
    #   - Existing projects (rows that predate this column) are added as NULL by
    #     the migration, which the one-shot `backfill_project_visibility`
    #     management command resolves to True/False based on the legacy
    #     thumbnail+publication criteria. Keying the backfill on NULL keeps it
    #     idempotent, so it never clobbers a later manual admin override.
    # A `default=False` is deliberately NOT used: Django would backfill every
    # pre-existing row with False on ADD COLUMN, silently hiding every
    # currently-visible project on the first deploy.
    is_visible = models.BooleanField(null=True, blank=True, default=None)
    is_visible.help_text = ("Controls whether this project is shown publicly (project gallery, "
                            "landing page, member pages, and as links from publications/talks/videos). "
                            "New projects start private so you can set them up and add people before "
                            "going live; check this when the project is ready to be public.")
    is_visible.verbose_name = "Visible on website"


    # grants = models.ManyToManyField('Grant', blank=True)
    # grants.help_text = "Almost all projects in our lab are funded by grants. If you don't know about the project funding, please ask Jon."
   
    start_date = models.DateField(null=True, blank=True)
    end_date = models.DateField(null=True, blank=True)
    end_date.help_text = ("Set this when the project ends. Leave blank for ongoing work: a project "
                          f"with no end date can be shown as Past automatically after {INACTIVE_AFTER_DAYS} "
                          "days with no new publication, talk, poster, video, or tagged news item "
                          "(when the site's inactivity rule is switched on).")

    # Long-running projects (e.g., Project Sidewalk) can go a year without a new
    # artifact and still be very much alive. An explicit past end_date still wins.
    keep_active = models.BooleanField(default=False)
    keep_active.verbose_name = "Keep active (long-running project)"
    keep_active.help_text = ("Check for long-running projects that should stay Active even after "
                             f"{INACTIVE_AFTER_DAYS} days without a new publication, talk, poster, "
                             "video, or news item. Has no effect once the end date has passed.")
    project_umbrellas = models.ManyToManyField('ProjectUmbrella', blank=True)
    featured_video = models.ForeignKey('Video', blank=True, null=True, on_delete=models.SET_NULL, related_name='related_project')
    featured_code_repo_url = models.URLField(blank=True, null=True)
    website = models.URLField(blank=True, null=True)
    website.help_text = "The project's external website, if it has one (e.g., https://projectsidewalk.org)"
    data_url = models.URLField(blank=True, null=True)
    data_url.help_text = "The project's data repository, if it has one"
    keywords = models.ManyToManyField(Keyword, blank=True)

    # pis = models.ManyToOneField(Person, blank=True, null=True)
    # TODO: consider switching gallery_image var name to thumbnail
    gallery_image = models.ImageField(upload_to=IMAGE_DIR, blank=True, null=True, max_length=255, validators=[validate_image_upload])
    gallery_image.help_text = "This is the image which will show up on the project gallery page.\
                               It is not displayed anywhere else. After choosing an image, crop it right here\
                               using the cropper below — no need to save first."
    thumbnail_alt_text = models.CharField(max_length=1024, blank=True, null=True)

    # We use the django-image-cropping ImageRatioField https://github.com/jonasundderwolf/django-image-cropping
    # that simply stores the boundaries of a cropped image. You must pass it the corresponding ImageField
    # and the desired size of the cropped image as arguments. The size passed in defines both the aspect ratio
    # and the minimum size for the final image
    cropping = ImageRatioField('gallery_image', get_thumbnail_size_as_str(), size_warning=True)

    summary = models.TextField(null=True, blank=True)
    summary.help_text = ("Please supply a one-sentence summary of the project (max two sentences)." 
                         "This is an HTML-compatible field. You can use HTML tags to format the text.")

    about = models.TextField(null=True, blank=True)
    about.help_text = ("Keep the word count to roughly 150-300 words. This is an HTML-compatible field. You can use HTML tags to format the text."
                       "For example, you can use <b>bold</b>, <i>italics</i>, <a href='https://makeabilitylab.cs.washington.edu'>links</a>")

    updated = models.DateField(auto_now=True)

    objects = ProjectQuerySet.as_manager()

    def clean(self):
        """
        Validate that short_name (the URL slug) is unique case-insensitively.

        The project view resolves /projects/<slug>/ with
        ``short_name__iexact`` (see views/project.py), so two projects sharing a
        slug — even differing only in case — make get_object_or_404 raise
        MultipleObjectsReturned, i.e. a 500 on *both* project pages. There is no
        DB-level unique constraint yet (existing data must be de-duped first), so
        enforce it at the form layer here; the admin runs full_clean() and will
        surface this as a field error (#1156).
        """
        super().clean()
        if self.short_name:
            clash = Project.objects.filter(short_name__iexact=self.short_name)
            if self.pk:
                clash = clash.exclude(pk=self.pk)
            if clash.exists():
                raise ValidationError({
                    'short_name': (
                        f'A project with the slug "{self.short_name}" already exists. '
                        f'Slugs are compared case-insensitively because they are used '
                        f'in project URLs. Please choose a different short name.'
                    )
                })

            # The slug namespace also includes *retired* slugs (ProjectAlias), each
            # of which 301-redirects to its project (#944). Reject a short_name that
            # collides with another project's alias, or the alias's redirect and this
            # new project would fight over the same URL. Reclaiming this project's own
            # former slug is fine — save() clears that alias.
            from website.models.project_alias import ProjectAlias
            alias_clash = (ProjectAlias.objects
                           .filter(slug__iexact=self.short_name)
                           .exclude(project=self if self.pk else None))
            if alias_clash.exists():
                raise ValidationError({
                    'short_name': (
                        f'The slug "{self.short_name}" is a former slug of another project '
                        f'and still redirects there. Please choose a different short name.'
                    )
                })

    def save(self, *args, **kwargs):
        """
        This method overrides the default save method for the Project model.

        When a Project instance is saved, we check if the project's end_date has been set. 
        If it has, we iterate over all related ProjectRole instances where end_date is null
        and automatically set these end dates either to the Project end date or the person's
        lab departure date, whichever is earlier.
        """
        _logger.debug("Running Project.save() method...")

        # Both fields accept HTML and are output as markup (project page, API),
        # so clean them against the allowlist in website/utils/html_sanitize.py.
        self.summary = sanitize_rich_text(self.summary)
        self.about = sanitize_rich_text(self.about)

        # Capture the slug as it currently stands in the DB *before* saving, so we
        # can detect a rename below and record the old slug as a redirecting alias
        # (#944). None for a brand-new project (no row yet).
        old_short_name = None
        if self.pk is not None:
            old_short_name = (Project.objects
                              .filter(pk=self.pk)
                              .values_list('short_name', flat=True)
                              .first())

        # New projects are private by default (issue #1300). We set this at the
        # model layer (rather than via a field default) so it applies to every
        # creation path — admin, shell, seeds, tests — while leaving pre-existing
        # rows as NULL for the one-shot backfill to resolve. Only applies on
        # creation (no pk yet) and only when the caller hasn't set it explicitly.
        if self.pk is None and self.is_visible is None:
            self.is_visible = False

        super(Project, self).save(*args, **kwargs)  # Save the Project instance first

        # Auto-capture renames as redirecting aliases (#944). When short_name
        # changes, the previous slug becomes a ProjectAlias pointing at this
        # project so its old URL 301-redirects instead of 404ing.
        if old_short_name and self.short_name and old_short_name.lower() != self.short_name.lower():
            from website.models.project_alias import ProjectAlias
            # This project just vacated old_short_name, so it's the rightful owner
            # of that alias (update_or_create repoints any stale alias to us).
            ProjectAlias.objects.update_or_create(
                slug=old_short_name.lower(), defaults={'project': self})
            # If this project reclaimed a slug that was previously an alias, drop
            # that alias so it can't self-redirect (slug now resolves to a live
            # project).
            ProjectAlias.objects.filter(slug__iexact=self.short_name).delete()

        if self.end_date:
            # Get ProjectRoles related to the Project that have a null end_date
            project_roles_to_close = ProjectRole.objects.filter(project=self, end_date__isnull=True)
            
            # Log and update the ProjectRoles that will be automatically closed
            for project_role in project_roles_to_close:
                person = project_role.person

                # We need to check if a person has left the lab. If they have, we need to check
                # to see if their lab departure date is before the project end date. If it is,
                # we need to use the lab departure date as the project role end date.
                if not person.is_active:
                    # Get the latest end_date among the person's positions
                    latest_position = person.get_latest_position
                    if latest_position and latest_position.end_date:
                        # Use the earlier of the project's end_date and the person's leaving date
                        end_date = min(self.end_date, latest_position.end_date)
                    else:
                        end_date = self.end_date
                else:
                    end_date = self.end_date

                # Ids only: ProjectRole.__str__ names the project and the person.
                _logger.info(f"Automatically closing ProjectRole: {project_role.pk} "
                             f"(Project: {self.pk}) for Person: {person.pk} "
                             f"with end_date: {end_date}")
                
                # Update end_date of the ProjectRole
                project_role.end_date = end_date
                project_role.save()

    def get_sponsors(self):
        # Get all unique sponsors of the grants associated with the project
        return Sponsor.objects.filter(grant__projects__in=[self]).distinct()

    def get_featured_video(self):
        """
        This function returns the Project's video if it exists. 
        If the Project's video is null, it finds the most recent publication with a video and returns that.
        If no such publication exists, it returns None.

        Returns:
            Video: The video of the Project or the most recent publication with a video. None if no such video exists.
        """
        if self.featured_video is not None:
            return self.featured_video
        else:
            # Check for a project video
            recent_project_video = self.videos.order_by('-date').first()
            if recent_project_video is not None:
                return recent_project_video
    
            # Get the most recent publication asscoaited with this project with a video
            recent_publication_with_video = (Publication.objects
                                             .filter(video__isnull=False, projects=self)
                                             .order_by('-date').first())
            if recent_publication_with_video:
                return recent_publication_with_video.video
            else:
                return None

    def get_featured_code_repo_url(self):
        """
        This function returns the Project's code repository URL if it exists. 
        If the Project's code repository URL is null, it finds the most recent publication with a 
        code repository URL and returns that. If no such publication exists, it returns None.

        Returns:
            model.URLField: The code repository URL of the Project or the most recent publication 
                            with a code repository URL. None if no such URL exists.
        """
        if self.featured_code_repo_url is not None:
            return self.featured_code_repo_url
        else:
            # Get the most recent publication with a code repository URL
            recent_publication_with_code_repo_url = (Publication.objects
                                                     .filter(code_repo_url__isnull=False, projects=self)
                                                     .order_by('-date').first())
            if recent_publication_with_code_repo_url:
                return recent_publication_with_code_repo_url.code_repo_url
            else:
                return None
            
    def get_related_projects_by_pub(self):
        """Returns a QuerySet of the publicly visible projects that share publications with this project."""
        return (Project.objects.filter(is_visible=True, publication__in=self.publication_set.all())
                .exclude(id=self.id).distinct())

    def get_related_projects_by_grant(self):
        """Returns a QuerySet of the publicly visible projects that share grants with this project."""
        return (Project.objects.filter(is_visible=True, grant__in=self.grant_set.all())
                .exclude(id=self.id).distinct())

    def get_related_projects_by_umbrella(self, match_all_umbrellas=False):
        """
        Gets the publicly visible projects that share project umbrellas with this project.

        Related projects are rendered on public pages, so private and NULL
        (``is_visible`` not True) projects are always left out, for staff too.
        
        If match_all_umbrellas is True, it returns projects that share exactly the same project umbrellas.
        If match_all_umbrellas is False, it returns projects that share at least one project umbrella.
        
        Args:
            match_all_umbrellas (bool): Whether to match all project umbrellas or just one. Defaults to False.
        
        Returns:
            QuerySet: A QuerySet of Project instances that match the criteria.
        """
        if match_all_umbrellas:
            # If we want to match all project umbrellas,
            # we first annotate each project with the count of matching project umbrellas.
            # Then we filter the projects where the count of matching project umbrellas is equal to the count of project umbrellas in the current project.
            return (Project.objects.with_activity()  # dates on cards without a query each (#1473)
                    .filter(is_visible=True)
                    .annotate(matching_count=models.Count('project_umbrellas', filter=models.Q(project_umbrellas__in=self.project_umbrellas.all())))
                    .filter(matching_count=self.project_umbrellas.count())
                    .exclude(id=self.id)  # Exclude the current project from the results
                    .order_by('-start_date')  # Order the results by start_date in descending order
                    .distinct())  # Ensure each project is returned only once
        else:
            # If we want to match at least one project umbrella,
            # we simply filter the projects that have any of the same project umbrellas as the current project.
            return (Project.objects.with_activity()
                    .filter(is_visible=True, project_umbrellas__in=self.project_umbrellas.all())
                    .exclude(id=self.id)  # Exclude the current project from the results
                    .order_by('-start_date')  # Order the results by start_date in descending order
                    .distinct())  # Ensure each project is returned only once


    def get_project_leadership(self, buffer_days=timedelta(days=45)):
        """
        Retrieves the leadership roles in a project, distinguishing between active and inactive roles.

        Parameters:
        buffer_days (timedelta): The buffer period for determining active roles. Defaults to 45 days.

        Returns:
        dict: A dictionary containing lists of ProjectRole objects for PIs, active PIs, inactive PIs, 
            active Co-PIs, inactive Co-PIs, active student leads, inactive student leads, active postdoc leads, inactive postdoc leads,
            active research scientist leads, and inactive research scientist leads.
        """
        current_date = timezone.localdate()

        # Fetch all ProjectRole objects for the project at once
        # The .select_related('person') is a Django ORM method that can help optimize 
        # your database queries when dealing with related objects.
        # In Django, each time you access a foreign key, a new database query is executed. 
        # This can lead to a significant number of queries and can slow down your application, 
        # especially if you’re dealing with a lot of objects. This problem is often referred to 
        # as the “N+1 selects problem”.
        # 
        # The select_related method solves this problem by performing a SQL join and 
        # including the fields of the related object in the SELECT statement. This way,
        # when you access the related object, Django doesn’t need to hit the database again, 
        # because it has already fetched all the necessary data.
        #
        # In your case, select_related('person') will fetch the related Person objects at 
        # the same time as it fetches the ProjectRole objects. So later, when you do role.person 
        # in your code, Django won’t need to make an additional query to the database, because the 
        # Person object data was fetched in the original query.
        all_roles = ProjectRole.objects.filter(project=self).select_related('person')

        # Use list comprehensions to create lists of active and inactive roles
        active_roles = [role for role in all_roles if role.end_date is None or role.end_date >= current_date]
        # The end-date buffer keys on an explicit end_date (has_ended), not on the
        # derived Past status (is_past): a project that went Past by inactivity
        # has no end date to measure the buffer from, and its still-open roles
        # are its leads of record (#1473).
        if self.has_ended(today=current_date):
            active_roles += [role for role in all_roles if role.end_date is not None and role.end_date >= self.end_date - buffer_days]
            # A role ending after today matches both rules; keep it once, in order.
            active_roles = list(dict.fromkeys(active_roles))

        # Convert active_roles to a set for faster lookups
        active_roles_set = set(active_roles)

        # Create a set of persons in active roles
        active_persons = {role.person for role in active_roles_set}

        # Filter inactive roles to exclude those with persons in active roles
        inactive_roles = [role for role in all_roles if role.person not in active_persons]

        # Use list comprehensions to create lists of different types of roles
        all_PIs = [role for role in all_roles if role.lead_project_role == LeadProjectRoleTypes.PI]
        active_PIs = [role for role in active_roles if role.lead_project_role == LeadProjectRoleTypes.PI]
        inactive_PIs = [role for role in inactive_roles if role.lead_project_role == LeadProjectRoleTypes.PI]

        active_CoPIs = [role for role in active_roles if role.lead_project_role == LeadProjectRoleTypes.CO_PI]
        inactive_CoPIs = [role for role in inactive_roles if role.lead_project_role == LeadProjectRoleTypes.CO_PI]
        inactive_PIsAndCoPIs = inactive_PIs + inactive_CoPIs

        active_student_leads = [role for role in active_roles if role.lead_project_role == LeadProjectRoleTypes.STUDENT_LEAD]
        inactive_student_leads = [role for role in inactive_roles if role.lead_project_role == LeadProjectRoleTypes.STUDENT_LEAD]

        active_postdoc_leads = [role for role in active_roles if role.lead_project_role == LeadProjectRoleTypes.POSTDOC_LEAD]
        inactive_postdoc_leads = [role for role in inactive_roles if role.lead_project_role == LeadProjectRoleTypes.POSTDOC_LEAD]

        active_research_scientist_leads = [role for role in active_roles if role.lead_project_role == LeadProjectRoleTypes.RESEARCH_SCIENTIST_LEAD]
        inactive_research_scientist_leads = [role for role in inactive_roles if role.lead_project_role == LeadProjectRoleTypes.RESEARCH_SCIENTIST_LEAD]

        return {
            'all_PIs': all_PIs,
            'active_PIs': active_PIs,
            'inactive_PIs': inactive_PIs,
            'active_CoPIs': active_CoPIs,
            'inactive_CoPIs': inactive_CoPIs,
            'inactive_PIsAndCoPIs': inactive_PIsAndCoPIs,
            'active_student_leads': active_student_leads,
            'inactive_student_leads': inactive_student_leads,
            'active_postdoc_leads': active_postdoc_leads,
            'inactive_postdoc_leads': inactive_postdoc_leads,
            'active_research_scientist_leads': active_research_scientist_leads,
            'inactive_research_scientist_leads': inactive_research_scientist_leads,
        }

    
    def get_thumbnail_alt_text(self):
        if not self.thumbnail_alt_text:
            return "This is the thumbnail image for the project " + self.name
        else:
            return self.thumbnail_alt_text

    def get_pis(self):
        """Returns the PIs for the project as a QuerySet of Person objects.

        PI status is tracked on ``ProjectRole.lead_project_role`` (not on the
        Project itself), so we filter the project's roles by that field.
        """
        return Person.objects.filter(
            projectrole__project=self,
            projectrole__lead_project_role=LeadProjectRoleTypes.PI,
        ).distinct()

    def get_co_pis(self):
        """Returns the Co-PIs for this project as a QuerySet of Person objects.

        Co-PI status is tracked on ``ProjectRole.lead_project_role`` (not on the
        Project itself), so we filter the project's roles by that field.
        """
        return Person.objects.filter(
            projectrole__project=self,
            projectrole__lead_project_role=LeadProjectRoleTypes.CO_PI,
        ).distinct()

    def has_award(self):
        """
        Returns true if one or more publications have an award.

        Returns:
            bool: True if one or more publications have an award, False otherwise.
        """
        # Check if any publication has an award (not null and not an empty string)
        return self.publication_set.filter(award__isnull=False).exclude(award__exact='').exists()

    def can_show_online(self):
        """
        Returns True if this project should be shown publicly.

        As of issue #1300 this is governed solely by the ``is_visible`` flag
        (editor-controlled) rather than the old "has a thumbnail AND a
        publication" heuristic. Kept as a method because templates reference
        ``project.can_show_online`` to decide whether to link to a project.
        ``is_visible`` may transiently be None for legacy rows before the
        ``backfill_project_visibility`` command runs; None is treated as private.
        """
        return bool(self.is_visible)

    def has_thumbnail(self):
        """Returns true if a project thumbnail has been set"""
        # From: https://stackoverflow.com/a/8850547
        return bool(self.gallery_image)

    def has_publication(self):
        """
        Returns True if the project has at least one publication.

        Returns:
            bool: True if the project has at least one publication, False otherwise.
        """
        return self.publication_set.exists()

    def get_most_recent_publication(self):
        """
        Returns the most recent publication for the project.

        Returns:
            Publication: The most recent publication if it exists, None otherwise.
        """
        return self.publication_set.order_by('-date').first()


    def has_artifact(self):
        """
        Returns true if project has at least one artifact (pub, talk, or video)
        """
        return self.get_most_recent_artifact() is not None

    def has_ended(self, today=None):
        """
        Returns true if the project's explicit end_date is strictly in the past
        (a project is still active on its end date).

        This is a data fact, not the displayed status: ProjectRole.save() uses it
        to auto-close roles, which must not happen just because a project went
        quiet. The site's Active/Past status (listing, landing page, admin
        Status column) also counts a year of inactivity as Past (#1473); for
        that, use is_past() or ProjectQuerySet.active()/past(), which agree
        with this method whenever end_date is set.

        :param today: the site-local date to compare against; defaults to
            timezone.localdate(). Pass it when the caller has already read the
            clock, so one call never mixes two dates across midnight.
        """
        if today is None:
            today = timezone.localdate()
        return self.end_date is not None and self.end_date < today

    def get_last_activity_date(self):
        """
        Returns the latest of the newest related publication/talk/poster/video/
        news date and start_date, or None if there is none (#1473).

        Uses the ``last_activity_date`` annotation from
        ``Project.objects.with_activity()`` (or, while the rule is on,
        ``active()``/``past()``) when present, so listing pages don't run a
        query per card. Otherwise it runs
        one query and caches the result on the instance. Nothing invalidates
        that cache: re-fetch the project after linking a new artifact to it.
        """
        if 'last_activity_date' not in self.__dict__:
            self.last_activity_date = (Project.objects.with_activity()
                                       .filter(pk=self.pk)
                                       .values_list('last_activity_date', flat=True)
                                       .first()) if self.pk else self.start_date
        return self.last_activity_date

    def is_inactive(self, today=None):
        """
        True if the inactivity rule alone makes this project Past, whether or
        not the rule is enabled: no end_date, not keep_active, and last activity
        more than INACTIVE_AFTER_DAYS ago. Mirrors ProjectQuerySet.inactive().

        :param today: the site-local date; defaults to timezone.localdate().
        """
        if self.end_date is not None or self.keep_active:
            return False
        if today is None:
            today = timezone.localdate()
        last = self.get_last_activity_date()
        return last is not None and last < today - timedelta(days=INACTIVE_AFTER_DAYS)

    def is_past(self, today=None):
        """
        Returns true if the project is shown as Past (#1473): its end_date has
        passed, or, while the inactivity rule is enabled
        (``inactivity_past_enabled()``), it has no end_date, isn't keep_active,
        and its last activity is more than INACTIVE_AFTER_DAYS ago. Mirrors
        ProjectQuerySet.past().

        :param today: the site-local date; defaults to timezone.localdate().
            Pass it when the caller has already read the clock.
        """
        if today is None:
            today = timezone.localdate()
        if self.end_date is not None:
            return self.has_ended(today=today)
        return inactivity_past_enabled() and self.is_inactive(today=today)

    def is_past_by_inactivity(self, today=None):
        """True if the project is Past only because it went quiet (no end_date)."""
        return self.end_date is None and self.is_past(today=today)

    def get_display_end_date(self, today=None):
        """
        The end date for the project page's date range: the explicit end_date if
        set (even a future one, e.g. "2029–2031"), otherwise the last activity
        date for a project that is past by inactivity, otherwise None (shown as
        "Present").
        """
        if self.end_date is not None:
            return self.end_date
        if self.is_past_by_inactivity(today=today):
            return self.get_last_activity_date()
        return None

    def get_card_end_date(self, today=None):
        """
        The end date for a project card's date range (listing, landing and
        member pages). Unlike get_display_end_date(), an Active project shows
        "Present" even when it has a future end_date, as cards always have:

        - ended (end_date passed): the end_date;
        - Past by inactivity: the last activity date (e.g. "2014 – 2018");
        - otherwise None, shown as "Present".
        """
        if today is None:
            today = timezone.localdate()
        if self.has_ended(today=today):
            return self.end_date
        if self.is_past_by_inactivity(today=today):
            return self.get_last_activity_date()
        return None

    def get_most_recent_artifact_date(self):
        """
        Returns the most recent artifact date (if one exists); otherwise None
        :return: the most recent artifact date (if one exists); otherwise None
        """
        most_recent_artifact_tuple = self.get_most_recent_artifact()
        if most_recent_artifact_tuple is not None:
            return most_recent_artifact_tuple[0]
        else:
            return None

    get_most_recent_artifact_date.short_description = "Most Recent Artifact Date"

    def get_most_recent_artifact_type(self):
        """
        Returns either "Publication", "Talk", or "Video" or None
        :return: either "Publication", "Talk", or "Video" or None
        """
        most_recent_artifact_tuple = self.get_most_recent_artifact()
        if most_recent_artifact_tuple is not None:
            most_recent_artifact = most_recent_artifact_tuple[1]
            if type(most_recent_artifact) is Publication:
                return "Publication"
            elif type(most_recent_artifact) is Talk:
                return "Talk"
            elif type(most_recent_artifact) is Video:
                return "Video"
        else:
            return None

    get_most_recent_artifact_type.short_description = "Most Recent Artifact Type"

    def get_publication_count(self):
        """
        Returns the number of publications associated with this project
        :return: the number of publications associated with this project
        """
        return self.publication_set.count()

    get_publication_count.short_description = "Pubs"

    def get_video_count(self):
        """
        Returns the number of videos associated with this project
        :return: the number of videos associated with this project
        """
        return self.videos.count()

    get_video_count.short_description = "Videos"

    def get_banner_count(self):
        """
        Returns the number of banners associated with this project
        """
        return self.banner_set.count()
    
    get_banner_count.short_description = "Banners"

    def get_talk_count(self):
        """
        Returns the number of talks associated with this project
        :return: the number of talks associated with this project
        """
        return self.talk_set.count()

    get_talk_count.short_description = "Talks"

    def get_most_recent_roles(self):
        """
        Returns the most recent ProjectRole for each person that has worked on the project
        :return: QuerySet of ProjectRole instances
        """
        # Annotate each person with the date of their most recent role
        people = Person.objects.annotate(most_recent_role_date=Max('projectrole__start_date'))

        # Get the ProjectRoles that match the most recent role date for each person
        most_recent_roles = ProjectRole.objects.filter(
            person__in=people,
            start_date__in=[person.most_recent_role_date for person in people]
        )

        return most_recent_roles

    def get_people(self, sorted_by="time_on_project"):
        """
        Returns a QuerySet of all people who have worked on the project
        :return: QuerySet of Person instances
        """
        if sorted_by == "time_on_project":
            # Calculate time_worked as the difference between end_date and start_date.
            # If end_date is None (an ongoing role), coalesce to today. Note: an
            # `F(...) if F(...) is not None else ...` expression is always truthy
            # (an F object is never None), so the coalescing must happen in the DB
            # via Coalesce, not a Python conditional.
            time_worked = ExpressionWrapper(
                Coalesce(
                    F('projectrole__end_date'),
                    Value(timezone.localdate(), output_field=fields.DateField()),
                ) - F('projectrole__start_date'),
                output_field=fields.DurationField()
            )
            return Person.objects.filter(projectrole__project=self).annotate(
                total_time_worked=Sum(time_worked)
            ).order_by('-total_time_worked').distinct()
        elif sorted_by == "start_date":
            # Sort by earliest start date
            return Person.objects.filter(projectrole__project=self).annotate(
                earliest_start_date=Min('projectrole__start_date')
            ).order_by('earliest_start_date').distinct()
        elif sorted_by == "alphabetical":
            # Sort by last name, then first name
            return Person.objects.filter(projectrole__project=self).order_by('last_name', 'first_name').distinct()
        else:
            return Person.objects.filter(projectrole__project=self).distinct()
    
    def get_contributors(self):
        """
        Returns a QuerySet of all people who have ProjectRoles associated with this project
        and who are listed as co-authors on any publications associated with this project.
      
        """
        # Get all people who have roles in this project
        role_people = ProjectRole.objects.filter(project=self).values_list('person', flat=True).distinct()

        # Get all authors from publications associated with this project
        publication_people = Publication.objects.filter(projects=self).values_list('authors', flat=True).distinct()

        # Combine the two querysets
        all_people = role_people.union(publication_people)

        return all_people

    def get_contributor_count(self):
        """
        Returns the total number of people with ProjectRoles associated with this project
        and who are listed as co-authors on any publications associated with this project.
        It should always be >= the number of people returned by get_people_count()
        """
        return self.get_contributors().count()

    get_contributor_count.short_description = "Contributors"

    def get_people_count(self):
        """
        Returns the number of people involved in the project
        """
        return self.projectrole_set.values('person').distinct().count()

    get_people_count.short_description = "Num People"

    def get_current_member_count(self):
        """
        Returns the number of current members
        """
        return self.projectrole_set.filter(end_date__isnull=True).values('person').distinct().count()

    get_current_member_count.short_description = "Num Current Members"

    def get_past_member_count(self):
        """
        Returns the number of past members
        """
        return self.projectrole_set.filter(end_date__isnull=False).values('person').distinct().count()

    get_past_member_count.short_description = "Num Past Members"

    def get_most_recent_artifact(self):
        """
        Returns the most recent artifact (publication, talk, or video) as tuple of (date, artifact)
        :return: the most recent artifact, a tuple of (date, artifact)
        """
        mostRecentArtifacts = []

        if self.publication_set.exists():
            mostRecentPub = self.publication_set.latest('date')
            mostRecentArtifacts.append((mostRecentPub.date, mostRecentPub))

        if self.talk_set.exists():
            mostRecentTalk = self.talk_set.latest('date')
            mostRecentArtifacts.append((mostRecentTalk.date, mostRecentTalk))

        if self.videos.exists():
            mostRecentVideo = self.videos.latest('date')
            mostRecentArtifacts.append((mostRecentVideo.date, mostRecentVideo))

        if len(mostRecentArtifacts) > 0:
            return max(mostRecentArtifacts, key=lambda artifact: artifact[0])
        else:
            return None

    get_most_recent_artifact.short_description = "Most Recent Artifact"


    def get_project_dates_str(self):
        """
        Returns a string representation of the project's start and end dates,
        using get_display_end_date() as the end: the explicit end_date (past or
        future), or the last activity date for a project that is Past by
        inactivity (#1473).
        If the start and end years match, it returns that year.
        If there is no end, it returns 'start_year–Present'.
        Otherwise, it returns 'start_year–end_year'.
        """
        # start_date is nullable, so a project may have none. Without it there's
        # no range to format; return "" so the template renders nothing rather
        # than 500ing on self.start_date.year (#1278).
        if self.start_date is None:
            return ""

        # Explicit end_date, or the last-activity date for a project that is
        # past by inactivity (#1473); None means it's still active.
        end_date = self.get_display_end_date()

        # If there's no end, return 'start_year–Present'
        if end_date is None:
            return f"{self.start_date.year}–Present"

        # If start_date and end_date are in the same year, return that year
        if self.start_date.year == end_date.year:
            return str(self.start_date.year)

        # Otherwise, return 'start_year–end_year'
        return f"{self.start_date.year}–{end_date.year}"


    def get_display_short_name(self):
        """
        Returns the short display label for compact UI (publication, talk, and
        video cards). Falls back to the full `name` when `display_short_name` is
        blank or unset (#1156). Note this is distinct from `short_name`, which is
        the lowercase, no-spaces URL slug.
        """
        return self.display_short_name or self.name

    def __str__(self):
        return self.name