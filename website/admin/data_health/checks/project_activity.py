"""
Data-health check: projects shown as Past only because they went quiet (#1473).

The public site derives a project's Active/Past status (see
``Project.is_past()``): with no ``end_date``, a project goes Past after
``INACTIVE_AFTER_DAYS`` (365) days with no new publication, talk, poster, video,
or tagged news item (``start_date`` counts too, as a grace period). That guess
is never written to the database, so this check lists the projects it applies
to, for an editor to confirm:

- **inactive** — Past by inactivity. Set a real end date if it's done, or check
  "Keep active" if it's a long-running project that's still alive.
- **no activity signal** — no start date and nothing linked, so the site can't
  judge and keeps it Active. Add a start date (and artifacts).

Only visible projects are listed; ``keep_active`` projects and projects with an
``end_date`` are skipped (an editor already decided). Read-only.
"""

from django.utils import timezone

from website.admin.data_health.registry import HealthCheck, register_check
from website.models import Project


@register_check
class ProjectActivityCheck(HealthCheck):
    slug = 'project-activity'
    title = 'Projects past by inactivity'
    description = (
        'Visible projects with no end date that the site shows as Past because '
        'nothing new has been linked to them in a year, or that have no start '
        'date or activity at all. Set an end date, or check "Keep active".'
    )
    group = 'Projects'
    link_model = 'project'
    columns = [
        'id', 'name', 'short_name', 'start_date', 'last_activity_date',
        'days_inactive', 'issues',
    ]

    def get_rows(self):
        today = timezone.localdate()
        rows = []
        projects = (Project.objects
                    .filter(is_visible=True, end_date__isnull=True, keep_active=False)
                    .with_activity())
        for project in projects:
            last = project.last_activity_date
            if last is None:
                issue = 'no activity signal'
            elif project.is_past():
                issue = 'inactive'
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
