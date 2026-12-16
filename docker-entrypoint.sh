#!/bin/bash

# This docker-entrypoint script is based on https://stackoverflow.com/a/33993532/388117

echo "*************** docker-entrypoint.sh ***************************"
echo "Running 'docker-entrypoint.sh', which executes two things"
echo "1. Runs the startup data-maintenance commands (and, in local dev only, migrate)"
echo "2. Starts server"
echo "******************************************"

echo "But first, let's print out some environment-related contexts to ensure we're all on the same page:"
echo ""

echo "Python info:"
which python
python --version

echo ""
echo "Django version:"
python3 -m django --version

echo ""
echo "pip3 list:"
pip3 list

echo ""
echo "User (whoami output):"
whoami

echo ""
echo "pwd":
pwd

echo ""
echo "Directory (la -al) info:"
ls -al

echo ""
echo "Directory info for media (la -al media):"
ls -al media

echo ""

# This is related to the permissions issues I'm having with WSL2 and Docker
# https://stackoverflow.com/q/69575151/388117
# setfacl -m u:48:rwx /code
# chown -R apache /code

echo "****************** STEP -2/5: docker-entrypoint.sh ************************"
echo "-2. Running 'python manage.py tidy_rotated_logs' to delete numbered copies of debug.log"
echo "******************************************"
# The log is a single file (backupCount=0 in settings.py); this deletes the
# debug.log.<n> copies an earlier configuration left in the media tree. It runs
# first so they are gone as early as possible. Idempotent and never fatal.
python manage.py tidy_rotated_logs

# Capture build/version info for the /version/ endpoint (#1366).
# The servers deploy via git, so .git is present and `git rev-parse` works; we
# capture the short SHA + a timestamp ONCE here (not per request) into a small
# build-info.json that website/views/version.py reads. Falls back to "unknown"
# if git isn't available (the view also tolerates a missing file).
#
# On the servers /code is a bind-mount of the runner's checkout, owned by
# another user, so git's "dubious ownership" guard would otherwise refuse to
# run -- mark /code safe first (-c is process-local, no global config side
# effects). git is installed in the Dockerfile.
echo "****************** STEP -1/5: docker-entrypoint.sh ************************"
echo "-1. Writing build-info.json (git sha + build timestamp) for /version/"
echo "******************************************"
GIT_SHA=$(git -c safe.directory=/code -C /code rev-parse --short HEAD 2>/dev/null || echo "unknown")
BUILT_AT=$(date --iso-8601=seconds 2>/dev/null || echo "unknown")
# Export both so every Gunicorn worker reads the same values from its
# environment (#1459). On the servers the container user cannot write /code, so
# the build-info.json below fails there; the exported variables are what
# /version.json reports. The deploy workflows pass ML_GIT_SHA (the full commit
# SHA from GitHub Actions); otherwise use the short SHA computed above.
export ML_GIT_SHA="${ML_GIT_SHA:-$GIT_SHA}"
export ML_BUILT_AT="$BUILT_AT"
echo "git_sha=$ML_GIT_SHA built_at=$ML_BUILT_AT"
# Record the same SHA /version.json reports, but only a hex SHA or "unknown",
# so a stray value can never break the JSON. (A [[ =~ ]] test, not grep: grep
# would accept a multi-line value whose first line matches.)
BUILD_INFO_SHA="$ML_GIT_SHA"
if ! [[ "$BUILD_INFO_SHA" =~ ^([0-9a-f]{7,40}|unknown)$ ]]; then
  BUILD_INFO_SHA="unknown"
fi
# 2>/dev/null comes first so the shell's own "Permission denied" for the
# redirect is quiet too.
printf '{"git_sha": "%s", "built_at": "%s"}\n' "$BUILD_INFO_SHA" "$BUILT_AT" 2>/dev/null > build-info.json \
  || echo "Could not write build-info.json (read-only checkout); using ML_GIT_SHA/ML_BUILT_AT instead"

# Static files are not collected here: the Dockerfile does it while building the
# image (#1528).

#python manage.py datetodatetime

echo "****************** STEP 1.1/5: docker-entrypoint.sh ************************"
echo "1.1 Running 'python manage.py wait_for_db' to wait until Postgres accepts connections"
echo "******************************************"
# Deploys recreate every container at once, so Postgres may still be starting.
# Without this wait the schema steps below could fail on a refused connection
# and be skipped, because this script carries on when a step fails.
python manage.py wait_for_db || echo "wait_for_db gave up; continuing startup without a confirmed database"

# Database migrations (#1317). website/migrations/ is committed, and nothing
# here ever runs makemigrations: a migration is written on a laptop, reviewed
# and committed like any other code.
#
# On the servers (TEST, PROD) the container does NOT migrate. The deploy
# workflows run `manage.py migrate_safely` as a step of their own, after the
# image is built and before this container is replaced, so a failed migration
# fails the deploy, visibly, with the old site still serving. Migrating here
# as well would race that step and hide a failure in a log nobody reads.
#
# Local development migrates on start only when ML_MIGRATE_ON_START is "true",
# which docker-compose-local-dev.yml sets. The default is off, so a server can
# never pick it up by accident.
echo "****************** STEP 2/5: docker-entrypoint.sh ************************"
if [ "$ML_MIGRATE_ON_START" = "true" ]; then
  echo "2. Running 'python manage.py migrate' (ML_MIGRATE_ON_START=true)"
  echo "******************************************"
  python manage.py migrate --noinput
else
  echo "2. Not migrating on start: the deploy workflow runs 'manage.py migrate_safely' (#1317)"
  echo "******************************************"
fi

echo "****************** STEP 3.1/5: docker-entrypoint.sh ************************"
echo "3.1 Running 'python manage.py add_missing_model_columns' to add any table/column the models define but the DB lacks"
echo "******************************************"
# Safety net from the years when website/migrations/ was gitignored and
# regenerated on every start, which could silently add nothing, so new model
# fields never reached the database. This compares each website model with the
# live schema and adds what is missing with Django's schema editor -- no
# migration files involved. Additive only (never drops or alters) and
# idempotent. A failure is reported and startup continues. With committed
# migrations it should find nothing; #1317 PR3 turns it into an alarm only.
python manage.py add_missing_model_columns || echo "add_missing_model_columns reported failures; continuing startup"

echo "****************** STEP 4/5: docker-entrypoint.sh ************************"
echo "4.0 Running 'python manage.py delete_unused_files' to delete unused files in file system"
echo "******************************************"
python manage.py delete_unused_files

echo "****************** STEP 4.1/5: docker-entrypoint.sh ************************"
echo "4.1 Running 'python manage.py thumbnail_cleanup' to delete unused thumbnails"
echo "******************************************"
python manage.py thumbnail_cleanup

echo "****************** STEP 4.2/5: docker-entrypoint.sh ************************"
echo "4.2 Running 'python manage.py generate_slugs_for_old_news_items' to generate slugs for old news items"
echo "******************************************"
python manage.py generate_slugs_for_old_news_items

echo "****************** STEP 4.2b/5: docker-entrypoint.sh ************************"
echo "4.2b Running 'python manage.py normalize_news_image_styles' to make legacy news images responsive (#1269)"
echo "******************************************"
python manage.py normalize_news_image_styles

echo "****************** STEP 4.3/5: docker-entrypoint.sh ************************"
echo "4.3 Running 'python manage.py auto_close_project_roles' to auto-close project roles"
echo "******************************************"
python manage.py auto_close_project_roles

echo "****************** STEP 4.4/5: docker-entrypoint.sh ************************"
echo "4.4 Running 'python manage.py remove_year_from_forum_name' to strip trailing years from Talk/Poster/Publication forum names (#1390)"
echo "******************************************"
python manage.py remove_year_from_forum_name

echo "****************** STEP 4.5/5: docker-entrypoint.sh ************************"
echo "3.1 Running 'python manage.py fix_sortedm2m_columns' to fix any missing sort_value columns"
echo "******************************************"
python manage.py fix_sortedm2m_columns

echo "****************** STEP 4.6/5: docker-entrypoint.sh ************************"
echo "4.6 Running 'python manage.py backfill_num_pages' to fill missing publication page counts"
echo "******************************************"
python manage.py backfill_num_pages

echo "****************** STEP 4.7/5: docker-entrypoint.sh ************************"
echo "4.7 Running 'python manage.py backfill_project_visibility' to resolve is_visible for legacy projects"
echo "******************************************"
python manage.py backfill_project_visibility

echo "****************** STEP 4.7b/5: docker-entrypoint.sh ************************"
echo "4.7b Running 'python manage.py backfill_original_filenames' to recover original upload filenames for never-renamed artifacts (#1391)"
echo "******************************************"
python manage.py backfill_original_filenames

echo "****************** STEP 4.8/5: docker-entrypoint.sh ************************"
echo "4.8 Running 'python manage.py recompute_url_names' to de-collide historical url_names (#1206)"
echo "******************************************"
python manage.py recompute_url_names

echo "****************** STEP 4.8b/5: docker-entrypoint.sh ************************"
echo "4.8b Running 'python manage.py seed_project_aliases' to redirect renamed project slugs (#944)"
echo "******************************************"
python manage.py seed_project_aliases

echo "****************** STEP 4.9/5: docker-entrypoint.sh ************************"
echo "4.9 Running 'python manage.py propagate_publication_projects' to link talks/videos/posters to their publication's projects (#649)"
echo "******************************************"
python manage.py propagate_publication_projects

echo "****************** STEP 4.10/5: docker-entrypoint.sh ************************"
echo "4.10 Running 'python manage.py setup_admin_groups' to create/refresh the Editors and Contributors admin groups (#1125)"
echo "******************************************"
python manage.py setup_admin_groups

echo "****************** STEP 4.10a/5: docker-entrypoint.sh ************************"
echo "4.10a Running 'python manage.py sanitize_rich_text_fields --dry-run' to report stored HTML in bio/about/description fields"
echo "******************************************"
# DRY RUN for now: it writes nothing and logs, per row that would change, the
# model, pk, field and the NAMES of the tags/attributes cleaning would remove
# (never content) to debug.log. Writes get enabled in a later release (drop
# --dry-run) once that output has been reviewed on both -test and prod and the
# allowlist in website/utils/html_sanitize.py widened if real content needs it.
# New and edited rows are already cleaned by each model's save(), but rows
# stored before that rule are NOT cleaned (and still render as stored) until
# --dry-run is removed here. Removing it is a release-checklist item.
python manage.py sanitize_rich_text_fields --dry-run || echo "sanitize_rich_text_fields failed; continuing startup"

echo "****************** STEP 4.10b/5: docker-entrypoint.sh ************************"
echo "4.10b Running 'python manage.py restandardize_artifact_filenames' to rename legacy talk/poster/pub files to the standardized scheme (#1401/#1404)"
echo "******************************************"
# The #1404 type-suffix migration ran here as a --dry-run first (2.29.0) so the
# scope could be reviewed in prod's debug.log (188 talks + 11 posters, zero
# publications); the one-time corpus rename went live in 2.29.1. Idempotent —
# on-scheme rows are skipped — so this stays in place for future rows.
python manage.py restandardize_artifact_filenames

echo "****************** STEP 4.10c/5: docker-entrypoint.sh ************************"
echo "4.10c Running 'python manage.py repair_diverged_artifact_filenames' to recover artifacts whose files were renamed on disk but not in the DB (#1390 dotted-name bug)"
echo "******************************************"
# Promoted from --dry-run in 2.29.1 after reviewing prod's inventory (#1390):
# 3 recoverable orphans; truly-missing files are logged as unrecoverable
# warnings for manual review. Divergence-gated and idempotent, so it stays.
python manage.py repair_diverged_artifact_filenames

echo "****************** STEP 4.10d/5: docker-entrypoint.sh ************************"
echo "4.10d Running 'python manage.py seed_sidewalk_participants' to backfill Project Sidewalk contributors from the NSF Crowd+AI annual reports"
echo "******************************************"
python manage.py seed_sidewalk_participants

echo "****************** STEP 4.10e/5: docker-entrypoint.sh ************************"
echo "4.10e Running 'python manage.py warm_api_thumbnails' to pre-generate the cropped thumbnails the public API serves (#1432)"
echo "******************************************"
# Idempotent: after the first run this is a couple of stat calls per row. Without
# it, the first API request after a deploy generates every derivative inline.
python manage.py warm_api_thumbnails

# echo "****************** STEP 4.3/5: docker-entrypoint.sh ************************"
# echo "4.3 Running 'python manage.py rename_person_images' to rename person images"
# echo "******************************************"
# python manage.py rename_person_images

# echo "****************** STEP 4.4/5: docker-entrypoint.sh ************************"
# echo "4.4 Running 'python manage.py rename_talk_files' to rename talk files"
# echo "******************************************"
# python manage.py rename_talk_files

# Start server
#
# Production-grade environments (TEST, PROD) run Gunicorn, the recommended WSGI
# server. Local development (DJANGO_ENV=DEBUG) keeps Django's `runserver` for
# its auto-reload on code edits, friendlier tracebacks, debug toolbar, and
# static-file serving under DEBUG=True. See issue #1034.
#
# This swap is entirely inside the container -- UW CSE's Apache still reverse-
# proxies requests to 127.0.0.1:8571 (-> container :8000) and serves /media/
# directly -- so it ships via the normal push-to-deploy path with no Apache/IT
# changes. CSS, JS and images come from Gunicorn too, at /assets/ (#1528).
#
# Gunicorn tuning (overridable via env vars in the compose file):
#   GUNICORN_WORKERS  number of worker processes. The (2*cores)+1 rule of thumb
#                     would be ~49 on the 24-core host, but that box is SHARED
#                     with all Project Sidewalk instances (see #959), so we
#                     default to a modest 3.
#   GUNICORN_TIMEOUT  per-request worker timeout in seconds. Gunicorn's default
#                     of 30s can kill slow admin operations (ImageMagick/PDF
#                     thumbnail generation), so we default to 120.
#
# --no-control-socket: Gunicorn 25.1+ opens a Unix control socket by default
# that can add, kill, or shut down workers (`gunicornc`). We never use it, so
# keep it closed rather than leave an extra control surface inside the
# container (#1460).
echo "****************** STEP 5/5: docker-entrypoint.sh ************************"
if [ "$DJANGO_ENV" = "TEST" ] || [ "$DJANGO_ENV" = "PROD" ]; then
  GUNICORN_WORKERS="${GUNICORN_WORKERS:-3}"
  GUNICORN_TIMEOUT="${GUNICORN_TIMEOUT:-120}"
  echo "5. Starting Gunicorn (DJANGO_ENV=$DJANGO_ENV, workers=$GUNICORN_WORKERS, timeout=${GUNICORN_TIMEOUT}s)"
  echo "******************************************"
  exec gunicorn makeabilitylab.wsgi:application \
    --bind 0.0.0.0:8000 \
    --workers "$GUNICORN_WORKERS" \
    --timeout "$GUNICORN_TIMEOUT" \
    --no-control-socket \
    --access-logfile - \
    --error-logfile -
else
  echo "5. Starting dev server with 'python manage.py runserver 0.0.0.0:8000' (DJANGO_ENV=$DJANGO_ENV)"
  echo "******************************************"
  exec python manage.py runserver 0.0.0.0:8000
fi