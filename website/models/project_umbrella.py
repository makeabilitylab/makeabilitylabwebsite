from django.core.exceptions import ValidationError
from django.db import models
from .keyword import Keyword

class ProjectUmbrella(models.Model):
    """A research topic that groups projects, shown as a filter on the Projects page.

    ``short_name`` is the value the Projects page filters on: each project card
    lists its umbrellas' short names joined by ``SHORT_NAME_DELIMITER`` and
    project-listing-filter.js splits them apart again, so ``clean_fields()`` rejects a
    short name that contains the delimiter (#1488).

    Example:
        >>> ProjectUmbrella(name="AR and VR", short_name="AR|VR").full_clean()
        Traceback (most recent call last):
        ...
        ValidationError: {'short_name': ['Short names cannot contain "|": ...']}
    """

    # Separator between topic short names in a card's data-project-keywords.
    # Must match the "|" hardcoded in templates/snippets/display_project_snippet.html
    # and KEYWORD_DELIMITER in static/website/js/project-listing-filter.js
    # (all three pinned by website/tests/test_project_listing_filter.py).
    SHORT_NAME_DELIMITER = "|"

    name = models.CharField(max_length=255)
    
    short_name = models.CharField(max_length=255)
    short_name.help_text = "Used for some UI elements, e.g., the project gallery page"
    
    keywords = models.ManyToManyField(Keyword, blank=True)

    def project_count(self):
        return self.project_set.count()

    project_count.short_description = 'Project Count'

    def clean_fields(self, exclude=None):
        """Also reject a short name containing the Projects-page topic delimiter.

        Done here rather than in ``clean()`` so the check honours ``exclude``:
        a ModelForm excludes fields it doesn't render and fields that already
        failed validation, and for those the instance still holds the stored
        value, which must not be reported as the submitted one.

        Not a field validator, so the field's deconstruction (and therefore
        every environment's migrations) is unchanged. It runs in the admin
        form, the only place umbrellas are created; ``objects.create()`` and
        ``loaddata`` bypass it.
        """
        try:
            super().clean_fields(exclude=exclude)
        except ValidationError as e:
            errors = e.error_dict
        else:
            errors = {}
        if ("short_name" not in (exclude or ()) and "short_name" not in errors
                and self.SHORT_NAME_DELIMITER in self.short_name):
            errors["short_name"] = [ValidationError(
                f'Short names cannot contain "{self.SHORT_NAME_DELIMITER}": the Projects '
                'page uses it to separate topics. Try "/" instead (e.g. "AR/VR").'
            )]
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Project Umbrella"