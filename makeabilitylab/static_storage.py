"""Storage for the collected static files (CSS, JS, images) (#1528).

``collectstatic`` runs while the Docker image is built and writes every file
twice: under its own name and under a content-hashed one. ``{% static %}`` then
links to the hashed name, so browsers can cache it forever and still pick up
each deploy's changes. ``settings.py`` selects this class.
"""

from whitenoise.storage import CompressedManifestStaticFilesStorage


class ForgivingManifestStaticFilesStorage(CompressedManifestStaticFilesStorage):
    """Hashed static files where a missing one can't take a page down.

    By default ``{% static %}`` raises for a name that isn't in the manifest,
    which turns one typo, or a missing manifest, into a 500 for the whole page.
    Here the link falls back to the unhashed name, and only that file 404s.

    ``collectstatic`` doesn't use ``stored_name()``, so a stylesheet that
    references a missing file still fails the image build.

    Example:
        >>> static('website/css/base.css')
        '/assets/website/css/base.3f1c0a9d2b4e.css'
        >>> static('website/css/no-such-file.css')
        '/assets/website/css/no-such-file.css'
    """

    def stored_name(self, name):
        try:
            return super().stored_name(name)
        except ValueError:
            # Don't log here. At each worker start WhiteNoise looks up a made-up
            # name for every file with a dot in it ("cropper.js" for
            # "cropper.min.js"), so a warning would fire dozens of times per
            # start and bury a real one.
            return name
