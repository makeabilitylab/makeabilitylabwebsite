"""
Data-health check: projects that are, or would be, Past only because they went
quiet (#1473).

The public site can derive a project's Active/Past status from its activity
(see ``Project.is_past()``): with no ``end_date``, a project goes Past after
``INACTIVE_AFTER_DAYS`` (365) days with no new publication, talk, poster, video,
or tagged news item (``start_date`` counts too, as a grace period). That rule is
switched by ``settings.PROJECT_INACTIVITY_PAST_ENABLED`` and is off by default.
The guess is never written to the database, so this check lists the projects it
applies to, for an editor to confirm:

- **inactive** (rule on) / **would be Past (inactive)** (rule off) — Past by
  inactivity, or would be once the rule is on. Set a real end date if it's
  done, or check "Keep active" if it's a long-running project that's still
  alive. While the rule is off this is the review list to work through before
  turning it on.
- **no activity signal** — no start date and nothing linked, so the site can't
  judge and keeps it Active. Add a start date (and artifacts).

Only visible projects are listed; ``keep_active`` projects and projects with an
``end_date`` are skipped (an editor already decided). Read-only.
"""

from django.utils import timezone

from website.admin.data_health.registry import HealthCheck, register_check
from website.models import Project
from website.models.project import inactivity_past_enabled

ISSUE_INACTIVE = 'inactive'
ISSUE_WOULD_BE_PAST = 'would be Past (inactive)'
ISSUE_NO_SIGNAL = 'no activity signal'


@register_check
class ProjectActivityCheck(HealthCheck):
    slug = 'project-activity'
    group = 'Projects'
    link_model = 'project'
    columns = [
        'id', 'name', 'short_name', 'start_date', 'last_activity_date',
        'days_inactive', 'issues',
    ]

    # title/description depend on the setting, which tests override, so they
    # are read per access rather than fixed at class definition.
    @property
    def title(self):
        if inactivity_past_enabled():
            return 'Projects past by inactivity'
        return 'Projects past by inactivity (rule off: would be Past)'

    @property
    def description(self):
        if inactivity_past_enabled():
            return ('Visible projects with no end date that the site shows as Past because '
                    'nothing new has been linked to them in a year, or that have no start '
                    'date or activity at all. Set an end date, or check "Keep active".')
        return ('The inactivity rule is OFF, so these projects are still shown as Active. '
                'They WOULD be Past once it is turned on (PROJECT_INACTIVITY_PAST_ENABLED): '
                'nothing new has been linked to them in a year. Before turning it on, set an '
                'end date on finished ones and check "Keep active" on any still alive. '
                'Projects with no start date or activity at all are listed too.')

    def get_rows(self):
        # One clock read for the whole check, so the cutoff and days_inactive
        # can't disagree across midnight.
        today = timezone.localdate()
        inactive_issue = ISSUE_INACTIVE if inactivity_past_enabled() else ISSUE_WOULD_BE_PAST
        rows = []
        projects = (Project.objects
                    .filter(is_visible=True, end_date__isnull=True, keep_active=False)
                    .with_activity())
        for project in projects:
            last = project.last_activity_date
            if last is None:
                issue = ISSUE_NO_SIGNAL
            elif project.is_inactive(today=today):
                issue = inactive_issue
            else:
                continue
            rows.append({
                'id': project.pk,
                'name': project.name,
                'short_name': project.short_name,
                'start_date': project.start_date,
                'last_activity_date': last,
                'days_inactive': (today - last).days if last else None,
                'issues': issue,
            })

        # Longest-dormant first; projects with no signal at the end.
        rows.sort(key=lambda r: (r['days_inactive'] is None, -(r['days_inactive'] or 0)))
        return rows
