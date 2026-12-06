"""
Settings for schema rehearsals (#1317): ``scripts/rehearse_schema.py`` points
Django at a throwaway replica of a server's schema with these.

Like ``settings_test`` (logging off, fast hashers, no login throttle), except:

* the database name, user and password come from ``REHEARSAL_DB_NAME`` /
  ``REHEARSAL_DB_USER`` / ``REHEARSAL_DB_PASSWORD``, because the replica is a
  separate database owned by a non-superuser role; and
* ``MIGRATION_MODULES`` is reset, so ``manage.py migrate`` reads the real
  ``website/migrations/`` exactly as a server would.

Usage (normally via the script, not by hand)::

    REHEARSAL_DB_NAME=schema_rehearsal REHEARSAL_DB_USER=schema_rehearsal \\
    REHEARSAL_DB_PASSWORD=... python manage.py migrate --settings=makeabilitylab.settings_rehearsal
"""

import os

from makeabilitylab.settings_test import *  # noqa: F401,F403

MIGRATION_MODULES = {}

DATABASES["default"]["NAME"] = os.environ["REHEARSAL_DB_NAME"]  # noqa: F405
DATABASES["default"]["USER"] = os.environ["REHEARSAL_DB_USER"]  # noqa: F405
DATABASES["default"]["PASSWORD"] = os.environ["REHEARSAL_DB_PASSWORD"]  # noqa: F405
