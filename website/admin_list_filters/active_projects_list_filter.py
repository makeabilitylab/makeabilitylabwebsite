from django.contrib import admin

# For lazy translations: https://docs.djangoproject.com/en/4.1/topics/i18n/translation/#lazy-translations
from django.utils.translation import gettext_lazy as _

class ActiveProjectsFilter(admin.SimpleListFilter):
    """
    This filter allows admin user to filter by whether a project is active or not.

    Uses the same derived status as the public site (#1473): a project is Past
    when its end_date has passed, or when it has no end_date, isn't marked
    keep_active, and has had no activity for a year (only while
    settings.PROJECT_INACTIVITY_PAST_ENABLED is on). See ProjectQuerySet.
    """

    # Human-readable title which will be displayed in the
    # right admin sidebar just above the filter options.
    title = 'project status'

    # Parameter for the filter that will be used in the URL query.
    parameter_name = 'active_project_status'

    default_value = 'Active'

    def lookups(self, request, model_admin):
        """
        Returns a list of tuples. The first element in each
        tuple is the coded value for the option that will
        appear in the URL query. The second element is the
        human-readable name for the option that will appear
        in the right sidebar.
        """
        return (
            ('All', _('All')), 
            ('Active', _('Active')),
            ('Past', _('Past')),
        )
    
    def value(self):
        """
        The selected status. An old bookmarked ``?active_project_status=Archived``
        link (the pre-#1473 name) is treated as ``Past``, so it both filters and
        highlights the Past option.
        """
        value = super().value()
        return 'Past' if value == 'Archived' else value

    def choices(self, cl):
        for lookup, title in self.lookup_choices:
            yield {
                'selected': self.value() == lookup,
                'query_string': cl.get_query_string({
                    self.parameter_name: lookup,
                }, []),
                'display': title,
            }

    def queryset(self, request, queryset):
        """
        Returns either an "active" projects queryset or a "past" projects queryset
        """
        if self.value() == 'Active' or self.value() == None:
            return queryset.active()
        elif self.value() == 'Past':  # includes old 'Archived' links, see value()
            return queryset.past()
        else:
            return queryset