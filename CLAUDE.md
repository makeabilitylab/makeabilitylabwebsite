# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Overview

Django website for the Makeability Lab at UW CSE (HCI / accessibility / urban computing research). Single Django app (`website`) inside a project named `makeabilitylab`, served via PostgreSQL and Docker. Python 3.13, Django 5.2 LTS, PostgreSQL 16.

## Running the site (local dev)

Everything runs in Docker. There is no native venv path — work inside the container.

```bash
# First time: build image, then start
docker build . -t makelab_image
docker-compose -f docker-compose-local-dev.yml up

# Convenience wrapper (supports --build, --buildnc, --verbose)
./run-docker-local-dev.sh

# Stop
docker-compose down
```

Site → http://localhost:8571 (container's 8000 mapped to host's 8571). Postgres exposed at host port `6543` (container 5432). The project root is bind-mounted to `/code`, so edits hot-reload — no rebuild needed unless `Dockerfile` or `requirements.txt` changes. (CSS/JS edits show up live only with `DEBUG` on, which is the default in `docker-compose-local-dev.yml`; see [Static files](#static-files-1528).)

To get a shell inside the running container:

```bash
docker exec -it makeabilitylabwebsite-website-1 bash
# Some Docker Compose versions: makeabilitylabwebsite_website_1
```

Inside the container, run Django commands as usual: `python manage.py <cmd>`.

A superuser is required to use `/admin` and add content; create one with `python manage.py createsuperuser` inside the container.

## Tests and accessibility checks

- Tests: `python manage.py test website --settings=makeabilitylab.settings_test` (inside container). The tests live in the `website/tests/` package (one `test_*.py` per concern; Django auto-discovers them) with shared DB fixtures in `website/tests/base.py`. The suite has two styles:
  - **Unit** — `SimpleTestCase` + `MagicMock` for pure logic (formatters, BibTeX generation, etc.); no DB, runs in ms.
  - **Integration** — `DatabaseTestCase` (subclass of Django's `TestCase`, in `tests/base.py`) for view / queryset / template regressions; each test runs in a transaction and rolls back. Has fixture helpers `make_person` / `make_publication` / `make_talk` / `make_news_item`.
  - When fixing a bug reachable through a real queryset, URL, or view, add a regression test in the matching style before applying the fix (matches the tests-first workflow).
  - **Always use `--settings=makeabilitylab.settings_test`** (logging off, fast hashers, no login throttle, inline banner conversions, plain static storage; CI points it at its Postgres via `DATABASE_HOST`). The test DB is built by running the committed migrations, as on a server; the old `MIGRATION_MODULES = {'website': None}` shim is gone (#1317). A leftover `test_makeability` from an aborted run: pass `--noinput`.
  - **CI:** `.github/workflows/test.yml` runs this same command on every push to `master` and every PR (free/unlimited for this public repo). It reports a green ✓ / red ✗ — it does not block pushes or the deploy. See the testing roadmap in #1278.
  - **Banner video tests (#1468):** `transaction.on_commit` callbacks never fire by themselves in a `TestCase`, so every test of a save that may queue a conversion wraps it in `self.captureOnCommitCallbacks(execute=True)` and asserts how many callbacks were registered; `settings_test.py` sets `BANNER_VIDEO_CONVERT_INLINE = True` so the captured callback runs the job in the test thread. ffprobe/ffmpeg are patched everywhere except `RealFfmpegTests` (`test_video_utils.py`), which runs the real commands and skips when ffmpeg is absent; `REQUIRE_FFMPEG=1` (set in CI's `test` job) turns that skip into a failure. The hero's video loading is covered by Playwright in `test_hero_carousel_e2e.py` (CI `e2e` job).
  - **Browser (e2e) tests (#1489):** a new Playwright test subclasses `PlaywrightLiveServerTestCase` from `website/tests/e2e_base.py` and never starts Playwright itself; the base owns the driver/Chromium lifecycle (class cleanups, so a failed launch still stops the driver) and skips the class when Playwright or Chromium is missing. Set `REQUIRE_PLAYWRIGHT=1` (the `e2e` job does) to make that skip a failure. `test_e2e_base.py` fails if a `test_*.py` module imports `playwright` directly. Add every new e2e module to the `e2e` job's module list in `.github/workflows/test.yml`, or it never runs in CI (the `test` job has no Playwright, so there it only skips).
  - **Coverage (#1278 item 4):** the CI `test` job wraps the suite in `coverage run` and publishes a table to the run's Summary; config is in `.coveragerc` (measures the `website` app, branch coverage on). It's **report-only** — no `--fail-under` gate; the number targets backfill. Run locally inside the container: `pip install -r requirements-dev.txt`, then `coverage run manage.py test website --settings=makeabilitylab.settings_test && coverage report` (or `coverage html` for a browsable `htmlcov/`).
- Accessibility (Pa11y CI + Axe, WCAG 2.0 AA): start the site, then `docker-compose -f docker-compose-local-dev.yml --profile testing run --rm a11y`. URLs to scan are configured in `.pa11yci.json`. Run this before submitting UI changes.

## Deployment

- **Push to `master`** → auto-deploys to `makeabilitylab-test.cs.washington.edu` via the `deployCSETest` GitHub Actions workflow (self-hosted CSE runner).
- **Migrations are a deploy step, not a startup step (#1317).** Both deploy workflows run: build (with `--build-arg ML_GIT_SHA`) → `compose up -d db` only if no db container is running (podman-compose replaces a service whose config changed, and the `ML_GIT_SHA` build arg changes it every deploy) → Preflight (settings, static files, and that uid 48 can read the image's code, #1533) → exit-code self-test (`compose run` must return exactly 42) → "Check the new image" (the one-off container's baked `ML_GIT_SHA` must equal `github.sha`, #1533) → `wait_for_db --timeout 30` → `manage.py migrate_safely` → `up -d --force-recreate`, each migrate step in a one-off `compose run --rm --no-deps -T website` container, in a per-server concurrency group that never cancels. `migrate_safely` sets a 3 s `lock_timeout` (exit 75 = lock not available, re-run the job) and reports failures as exception class + SQLSTATE + catalog identifiers only, never the message (a 23502's DETAIL is the whole row; the log is public). `SKIP_DEPLOY_MIGRATE=true` (repo variable) skips those steps, safe only for releases with no migrations. `deployProbe` (workflow_dispatch, **no `actions/checkout`**: the runner workspace is the deploy checkout, which still supplies the compose file and db-backup's scripts) checks the self-test and `wait_for_db` on a host, pass/fail only. `/version.json` reports `migrations_applied` (true/false, null on DB error; `website/utils/migration_status.py`). Full runbook: `docs/DEPLOYMENT.md` → "Database Migrations".
- **The servers run the code baked into the image, not the checkout (#1533).** `docker-compose.yml` has no `.:/code` mount (only media, `config.ini` and backup-status), the image is built with `.git` excluded and `/code` root-owned (read-only to uid 48), and the commit arrives as the `ML_GIT_SHA` build argument, never a runtime env entry (an empty one would hide the baked value). So a deploy that fails before the final `up -d --force-recreate` leaves the old container on its old code; the schema is not protected that way (each migration commits on its own), so every migration must work with the previous release's code. The variable `DEPLOY_REHEARSE_ABORT=true` (set on the `test` environment; the step exists only in `deploycse-test.yml`) makes a -test deploy stop after migrate, to rehearse an abort. Protection starts with the deploy after #1533's own. Still read from the checkout: db-backup's `./scripts` mount and Apache's `/robots.txt`. Reboot behaviour (restart service vs `compose up` from the workspace) is unconfirmed; asked IT 2026-12-16. `docker-compose-local-dev.yml` keeps `.:/code` for hot reload. Pinned by `test_server_image.py` and `test_deploy_migrate_steps.py`; runbook in `docs/DEPLOYMENT.md`.
- **Push a SemVer tag (e.g. `git tag 2.3.2 && git push --tags`)** → deploys to production `makeabilitylab.cs.washington.edu`.
- Bump `ML_WEBSITE_VERSION` and `ML_WEBSITE_VERSION_DESCRIPTION` in `makeabilitylab/settings.py` when cutting a release.
- Application logs: read `debug.log` over SSH on `makelab1`/`makelab2`/`recycle` under `/cse/web/research/makelab/www[-test]/`. Build/deploy logs are the workflow run logs in GitHub Actions (public: never print secrets there). **The web `/logs/` URL is gone — every path under it 404s on both hosts.** Check a deploy with `/version.json`: `git_sha` is the commit the running image was built from (on the servers, the full SHA baked in as the `ML_GIT_SHA` build argument and exported by the entrypoint, because the image has no `.git` and the container can't write `build-info.json` there, #1459/#1533); `version` comes from the same image; and `static_manifest_hash` should equal the one in that deploy's Preflight log. Don't rely on `built_at`, which is the container's start time. See `docs/DEPLOYMENT.md`.

### Server access model (important — shapes how anything ships to prod/test)

The maintainer does **not** have shell or admin access to the test or production servers. UW CSE IT (Jason Howe) owns and configured both; Apache/web-server and file-permission changes go through them, and much of the deployed tree is `apache:makelab`-owned. The only available controls and visibility are:

- **Deploys are push-only.** Push to `master` → test; push a SemVer tag → prod. There is **no way to run `docker` or `manage.py` directly** on either server.
- **SSH is read-mostly and limited to one jump host.** The maintainer can SSH to `recycle.cs.washington.edu` and read files on the shared CSE filesystem under `/cse/web/research/makelab/` (logs, the `media/` dir, `secret/config.ini`). There is **no SSH access to the host that runs the Docker stack** and no passwordless sudo.
- **The database is not reachable directly.** Prod Postgres runs as the `db` Docker container, bound to the Docker host's **loopback only**, so there is no tunnel/network path to it from a laptop or from `recycle`. (Credentials are moot anyway — see below.)
- **Therefore, any operation against prod/test data must run *inside* the container.** Ship it as a management command wired into `docker-entrypoint.sh` (the established one-shot pattern) and verify via the logs. For one-off offline analysis, request a DB snapshot from CSE IT rather than trying to connect remotely. To see a server's *schema* (not data), use the superuser-only Schema report under Data Health (#1492, below).
- **Never write personal or sensitive data to web-served paths** (`media/`, `static/`, `logs/`) — everything under them is publicly downloadable. (A stale public `dumped_data.json` was exactly this mistake.)

## Architecture

### Project layout

- `manage.py` → Django entry point, uses `makeabilitylab.settings`.
- `makeabilitylab/` → Django project (settings, root URLconf, WSGI). Root URLconf mounts `website.urls` at `/`, `admin.site.urls` at `/admin/`, ckeditor at `/ckeditor/`, and (only when `DEBUG_TOOLBAR_ENABLED`, i.e. local dev with `DEBUG` on) django-debug-toolbar at `/__debug__/`.
- `website/` → the single Django app. All models, views, admin, URLs, templates live here.
- `makeabilitylabwebsite/` → **not** a Python package; legacy folder holding deploy shell scripts (`rebuildanddeploy.sh`, `command`, `command-test`) formerly used by the deploy webhook (deploys now run from `.github/workflows/deploycse*.yml`). Don't confuse it with the Django project package above.
- `sortedm2m_filter_horizontal_widget/` → a vendored, locally-modified fork of the upstream `sortedm2m-filter-horizontal-widget` package (upstream is incompatible with Django 5.2). It is listed in `INSTALLED_APPS`; treat it as project source code, not a third-party library.
- `media/` → user-uploaded content (publications PDFs, images, talks). Bind-mounted, persists across container restarts.
- Static assets (CSS, JS, images) live under `website/static/` and the other two in-repo apps' `static/` folders. There is no collected copy in the checkout: `collectstatic` writes to `/staticfiles` inside the image (see [Static files](#static-files-1528)). A `static/` folder at the repo root is a leftover from before #1528 and can be deleted.

### The `website` app is split by concern, one file per model

Each domain concept gets a dedicated file across three parallel directories. When adding a new entity, create files in all three:

- `website/models/<thing>.py` — the model. All models are re-exported from `website/models/__init__.py`, so import as `from website.models import Person, Publication, …`.
- `website/admin/<thing>_admin.py` — the ModelAdmin, registered via `@admin.register(...)` decorator. Imported in `website/admin/__init__.py` purely to trigger registration.
- `website/views/<thing>.py` — view functions, re-exported via `website/views/__init__.py` (mostly `from .x import *`).

Custom admin organization lives in `website/admin/admin_site.py` (`MakeabilityLabAdminSite`). It overrides Django's default app-based grouping with workflow-based groups: Artifacts (Publications/Talks/Posters/Videos), People & News, Projects & Media, Grants & Funding, Configuration, Administration. Section order and which models go in which group are defined in `CUSTOM_GROUPS`. Update this when adding a new top-level model that should appear on the admin index.

**Admin users & permissions (#1125):** editing access is structured as personal accounts assigned to one of two declarative groups — `Editors` (PhD/staff, full content) and `Contributors` (ugrads/interns, submit-and-review, no deletes) — plus superuser (maintainer + a break-glass backup). Grant, Award, and all account-administration models are superuser-only. The groups' permission sets are the source of truth in `setup_admin_groups` (run on every container start via `docker-entrypoint.sh`, pinned by `test_setup_admin_groups`); group *membership* is managed in `/admin`. When adding a new model that editors should manage, add it to `EDITORS_MODELS`/`CONTRIBUTORS_SPEC` and update the test. Full reference + onboarding/offboarding runbook: `docs/ADMIN_USERS_AND_GROUPS.md`.

**Admin login throttling:** `django-axes` locks a *username* (not an IP — behind the CSE proxy the client address is unreliable) out of `/admin` login for 30 minutes after 10 wrong passwords; config is the `AXES_*` block in `settings.py`, pinned by `website/tests/test_login_throttle.py`. Superusers unlock an account by deleting its rows under Administration → Access attempts. Axes is wired in only when the package is importable (an image or a local-dev checkout can be out of step), and the repository variable `DISABLE_LOGIN_THROTTLE=true` plus a redeploy turns it off when every superuser is locked out; either state shows superusers a dashboard warning (`settings.LOGIN_THROTTLE`), deliberately not on the public `/version.json`. Usernames that match no account are recorded as a per-name keyed hash (`website/utils/login_throttle.py`) so a mistyped password is never stored; keep it per-name, because one shared counter would reveal which usernames exist. `settings_test.py` sets `AXES_ENABLED = False` because `client.login()` passes no request to the axes backend; tests that need a logged-in user should keep using `force_login`/`client.login` as before.

### Key model relationships

- A `Publication` is the central artifact. `Talk`, `Poster`, `Video` are related artifacts; the admin tip is to start from the Publication's edit page so shared fields (title, authors, date, venue) auto-fill on the children.
- `Person` ↔ `Project` via `ProjectRole` (with start/end dates). The `auto_close_project_roles` management command (run on every container start) closes expired roles.
- `Award` (separate from `Publication.award`) represents external recognitions; sectioned on the public Awards page by `AwardType`. Paper-level awards are NOT `Award` — they're on `Publication.award`. Keep this distinction in mind when modifying either.
- **Grant IDs come in two flavors (#1448) — don't conflate them.** `Grant.grant_id` is the *sponsor's* award ID (the NSF number); it is public and is serialized by the API. `Grant.uw_grant_id` (the UW/Workday grant worktag), `uw_award_number`, and `uw_award_name` are UW's *internal* administrative codes: never rendered publicly, deliberately absent from `GrantSerializer`'s field allowlist, and pinned that way by `test_api.py`. `GrantTrackingLink` holds admin-only bookmarks to the official UW CSE / UW Award Portal trackers, rendered atop the Grant changelist — they live in the DB, not in source, because the real URLs carry personal SharePoint sharing tokens and this repo is public. Grant is `view`-only for Editors (worktag lookup); `GrantAdmin.SUPERUSER_ONLY_FIELDS` hides funding amounts and proposal files from non-superusers.
- Many M2M relations use `SortedManyToManyField` (vendored `sortedm2m` widget) so display order is editor-controlled, not alphabetical.

### URL routing quirks

- `website/urls.py` exposes both `/projects/<name>/` and `/project/<name>/` (singular) for the same view — both must keep working; project URLs are linked from external sources.
- `/media/publications/<filename>` is served by the custom `serve_pdf` view (not Django's static serve), which does **fuzzy filename matching** so stale external links to renamed PDFs still resolve. Don't replace it with a plain static route.
- In `DEBUG=True`, `/media/...` is also served by Django's `serve()`. In production, the web server handles `/media/` directly.
- `/view-project-people/` (the internal acknowledgment-slide tool linked from the admin header) is **staff-only** (`staff_member_required` + `never_cache` on the view).
- `test_project_visibility_sweep.py` requests every public URL as an anonymous and a logged-in non-staff visitor and fails if any response names a project that is not `is_visible=True`; it also fails for a new route, named or not, that is neither swept nor exempted with a reason. When adding a public route, add a URL (and its expected status) there.

### Public REST API (`website/api/`, #1268)

A public, **read-only** DRF API at `/api/v1/` over already-public content
(publications, projects, grants, people, project leadership). Built on the
already-bundled `djangorestframework` (previously an unused dependency). Code
lives in the `website/api/` package (`serializers.py`, `views.py`, `urls.py`,
`middleware.py`), mounted by the **root** URLconf (`makeabilitylab/urls.py`),
configured by the `REST_FRAMEWORK` block in `settings.py`. GET-only, no auth, no
throttle (data is already public); paginated (`?page_size=`, max 100); every
payload uses absolute URLs. Cross-origin requests are allowed on `/api/` only
via the in-repo `ApiCorsMiddleware` (no `django-cors-headers` dependency).
`Person.email` is intentionally not serialized. Projects are gated to
`is_visible=True`, and so are the `projects` nested in publications and grants
(`VisibleProjectsListSerializer`, the summary serializer's
`list_serializer_class`) and the `?project=` filter; the people list is scoped
to actual members (those with a Position). Image fields follow one rule (#1432): `thumbnail` is a cropped, sized
derivative built by `website.utils.thumbnail_utils.get_cropped_thumbnail` (sizes
in `serializers.py`; keep each size's aspect ratio equal to the model's
`ImageRatioField`), `image_original` is the raw upload; `warm_api_thumbnails`
pre-generates the derivatives at container start. When adding a resource, follow
the existing viewset/serializer pattern and keep `v1` fields additive-only
(breaking changes → `v2`). Full reference: `docs/API.md`. Tests:
`website/tests/test_api.py`.

### Settings, config, and environment

- **Compose files per environment:** the servers run `docker-compose.yml` (test *and* prod — `makeabilitylabwebsite/rebuildanddeploy.sh` runs `docker compose up` with no `-f`, so it always picks the default `docker-compose.yml`; it only varies per-host env vars). Local dev runs `docker-compose-local-dev.yml` (passed explicitly with `-f`). `docker-compose-local-dev.yml` is **never** used on the servers.
- **Per-host wiring** (set by `rebuildanddeploy.sh`): test host `docker-test2` → `DJANGO_ENV=TEST`, mounts `secret/config-test.ini` + `www-test/` media; prod host `grabthar` → `DJANGO_ENV=PROD`, mounts `secret/config.ini` + `www/` media.
- `makeabilitylab/settings.py` reads `config.ini` (mounted at the project root, **not** committed) for `SECRET_KEY`, `DEBUG`, and `ALLOWED_HOSTS`.
- **Fail-closed server config:** when `DJANGO_ENV` is `PROD` or `TEST`, `read_server_setting()` in `settings.py` raises `ImproperlyConfigured` unless `config.ini` is readable and supplies a real `SECRET_KEY` and a non-empty `ALLOWED_HOSTS` (a `*` entry is allowed but warned about). A refusal fails the deploy workflows' Preflight step (`scripts/preflight_settings.py`), with the reason in the Actions log; the old container keeps running but on the new checkout, so fix or revert promptly. **Never read config.ini with a bare `config.get`/`config.read`:** configparser errors quote the value, and that log is public. Use `safe_config_get()`. The in-repo fallback key is public and is rejected on the servers; the dev fallbacks (`ALLOWED_HOSTS=['*']`) apply only locally. Pinned by `website/tests/test_server_config.py`. `SESSION_COOKIE_SECURE`/`CSRF_COOKIE_SECURE` are on for PROD/TEST only.
- **Prod/test `config.ini` has only a `[Django]` section — no `[Postgres]` section.** Per `settings.py`, a missing `[Postgres]` section means Django uses the fallback `DATABASES` default (`HOST='db'`) — i.e. the dockerized `db` service of the active compose file. A `[Postgres]` section, if added, would override it. So the DB is the in-stack `db` container in **every** environment (no external Postgres); on the servers that's the `db` service in `docker-compose.yml`.
- `DEBUG` resolution (`resolve_debug()` in `settings.py`): `DJANGO_ENV` of `PROD` **or `TEST`** forces False, whatever `config.ini` says → `config.ini [Django] DEBUG` → `DJANGO_ENV=DEBUG` forces True → default False. `django-debug-toolbar` is loaded only when `DEBUG` is on, off-server, and installed (`DEBUG_TOOLBAR_ENABLED`). Google Analytics is gated separately, on `DJANGO_ENV == 'PROD'` (the `google_analytics` context processor → `GOOGLE_ANALYTICS_ENABLED` in `base.html`), not on `debug`, so only production traffic is counted.
- `TIME_ZONE = 'America/Los_Angeles'`. `ML_WEBSITE_VERSION` in settings is shown in the admin header and used in release tagging.
- **Logging (#1283):** `debug.log` lives at `LOG_DIR/debug.log`, where `LOG_DIR` is `$ML_LOG_DIR` or `<BASE_DIR>/media` (`/code/media` in the container). Keep it inside `MEDIA_ROOT` — that's the tree bind-mounted to the shared CSE filesystem, so it's what makes the log readable over SSH at all. `ML_LOG_DIR` is unset everywhere today; it exists for non-`/code` hosts. `MEDIA_ROOT` is web-served, so never log anything sensitive. If the dir isn't writable the file handler degrades to a `NullHandler` rather than crashing `django.setup()`, and since there's no console on the servers that state surfaces via `/version.json` (`log_to_file`) and a superuser-only callout on the admin dashboard. The handler is `concurrent-log-handler` (#1439) because Gunicorn's 3 workers share one file: it takes a cross-process lock around every write and rollover, so the in-place truncation at `maxBytes` happens once, under the lock (the stdlib `RotatingFileHandler` raced on rollover across processes). Its lock file goes in a per-uid temp dir (`/tmp/makelab-log-locks-<uid>`), never the web-served media root and never shared across users. If the package isn't importable (in local dev the mounted checkout can be ahead of the image's site-packages) or no lock dir is usable, the handler degrades to the stdlib `RotatingFileHandler` instead of crashing `django.setup()`; `/version.json` reports which one is live as `log_rotation`. **The log is a single file:** it lives in the web-served media tree, so it is kept to one file under one fixed name. `backupCount=0`, so at `maxBytes` (30 MiB) the concurrent handler truncates `debug.log` in place and no `debug.log.<n>` copy is written; each rollover therefore drops the whole history (the degraded stdlib fallback gets `maxBytes=0`: it never rolls over and grows instead). The `tidy_rotated_logs` command, run first in `docker-entrypoint.sh`, **deletes** any `debug.log.<n>` copies left by the old six-backup configuration (counts only; a failure is a WARNING in `debug.log`, never a failed start); copy them off over SSH first if you want them. Log database ids, not names (see the auto-close lines in `auto_close_project_roles` and `Project.save`). `django.db.backends` is pinned to INFO so per-query SQL doesn't dominate the log (or the lock).

- **Database backups (#1443):** a `db-backup` sidecar service (in *both* compose files) runs `scripts/pg_backup.sh` hourly; the script is a single pass that writes one dated `pg_dump | gzip` per UTC day to `pg_backups/` **inside the postgres data volume**, prunes past `BACKUP_RETENTION_DAYS` (14, never the newest dump), and writes `status.json` to a small volume the website container mounts read-only. Dumps go inside the data volume on purpose — that's the volume CSE IT snapshots, so every snapshot carries a consistent restore point. Two things are load-bearing: the sidecar's `entrypoint` **must** stay overridden (the postgres image's own entrypoint would start a second server on that `PGDATA`), and the scheduling loop lives in the compose file rather than in the script (a loop inside the bind-mounted script would run stale code until the container is replaced; deploys do that with `--force-recreate`, a plain `docker compose up -d` doesn't unless its *config* changed). Each pass waits about a minute at most for Postgres before dumping, because a deploy restarts both together. Django only ever *reads* the status: `website/utils/backup_status.py` → `/version.json` (`backup_ok`), a superuser callout on the admin dashboard shown only when stale/failed, and a panel on Data Health. Dumps contain `Person.email` — never move one under a web-served path. Restore procedure, the `initdb`-refuses-a-non-empty-directory gotcha, and the two Docker-based restore harnesses (`scripts/test_backup_restore*.sh`): `docs/BACKUPS.md`.

- **Schema report (#1492):** Admin → Data Health → Schema report (`admin:data_health_schema_report`, superuser only) shows the `website` models' drift from the server's database in both directions, plus `django_migrations`, the on-disk migration names and, under `privileges`, whether the site's role is a superuser and which tables it doesn't own (booleans only; #1317); its Download (`admin:data_health_schema_download`) returns the whole `public` schema, the diff and the migration rows as JSON, built in memory (never written to disk, never logged). Code: `website/utils/schema_introspection.py` (catalog queries and the column-drift check, shared with `add_missing_model_columns`; it imports only `re` and `django.db` on purpose, because the entrypoint ignores that command's exit status, so an import error would silently stop startup repair) and `website/utils/schema_report.py` (the models side, the diff, migration state). Structure only: every query reads `pg_catalog` or `django_migrations`, pinned by `test_no_user_table_is_queried`. The expected side mirrors what Django's PostgreSQL schema editor creates for the constructs the `website` models use (FK indexes, `_like` pattern indexes, unique constraints); a construct it cannot derive becomes an `unsupported` diff entry rather than a silent skip, so extend `expected_table()` when a model starts using one. Tests: `website/tests/test_schema_report.py`. Reading it on a server: `docs/DEPLOYMENT.md` → "Reading a server's schema".
- **Schema rehearsal (#1317):** `scripts/schema_report_to_sql.py` turns a downloaded report into a commit-safe fixture (`fixture`: structure and migration names only, copied from fixed key lists; `meta` describes the server and is dropped) or into SQL that rebuilds that schema (`sql`). `scripts/rehearse_schema.py` loads the SQL as a non-superuser role into a throwaway `schema_rehearsal_<random>` database and checks that the replica's report matches the fixture; with `--run "migrate ..."` it then rehearses a deploy step and prints the diff afterwards. It uses `makeabilitylab/settings_rehearsal.py` and `manage.py dump_schema_report --output`. Fixtures live in `website/tests/fixtures/schema/`, and the CI `test` job round-trips each one and then runs `migrate_safely` on the replica. The two committed fixtures are **frozen** pre-baseline snapshots: `test_migration_names.py` fails if a committed migration reuses a `website` name either server generated for itself (Django would skip it there). Never refresh them in place. The converter treats the report as untrusted: it builds SQL from structured fields, never from the report's `definition` text, and refuses anything off its allowlist. Extend the allowlist deliberately, with a test. Tests: `website/tests/test_schema_report_to_sql.py`. How-to: `docs/DEPLOYMENT.md` → "Rehearsing against a server's schema".

### Container startup side effects (`docker-entrypoint.sh`)

Every container start runs, in order: `tidy_rotated_logs` → `wait_for_db` (deploys recreate Postgres too, so it may still be starting) → `migrate` **only if `ML_MIGRATE_ON_START=true`** (set only in `docker-compose-local-dev.yml`; the servers migrate in the deploy workflow instead, and nothing ever runs `makemigrations`) → `add_missing_model_columns` → `delete_unused_files` → `thumbnail_cleanup` → `generate_slugs_for_old_news_items` → `auto_close_project_roles` → `remove_year_from_forum_name` → `fix_sortedm2m_columns` → `setup_admin_groups` → `sanitize_rich_text_fields --dry-run` (report only, until its `debug.log` output has been reviewed on both servers) → `seed_sidewalk_participants` → `warm_api_thumbnails` → `runserver 0.0.0.0:8000`. If you add a one-shot data migration command under `website/management/commands/`, decide whether it belongs in this startup sequence.

### Static files (#1528)

The app serves its own CSS, JS and images. `collectstatic` runs in the `Dockerfile`, into `/staticfiles` (outside `/code`, which local dev mounts the checkout over), and WhiteNoise serves that folder at `/assets/` under content-hashed names with a ten-year `Cache-Control`. On the servers Apache answers everything under `/static/` from an old folder that deploys never update.

- **Never hard-code `/static/` (or `/assets/`).** Use `{% static %}` in templates and relative `url(../img/...)` in CSS. `test_static_files.py` fails on either in an `.html`, `.css` or `.js` file; Python files are not scanned.
- **A CSS reference to a missing file fails the image build**, so the deploy stops. Django also rewrites `url()` inside CSS comments, so an example path in a comment has to exist too. In a page, a missing file just 404s (`makeabilitylab/static_storage.py`).
- **The choice of storage in `settings.py` depends only on whether `whitenoise` is importable**, never on `DEBUG` or `DJANGO_ENV`: the image build has neither, and it must pick the same storage as the server. Without the package (an old image on a newer checkout) settings fall back to `/static/`; `/version.json` then reports `static_serving` as `legacy: ...`.
- **The deploy preflight checks that the image has `whitenoise` and a usable static manifest**, and prints the manifest hash, which `/version.json` reports as `static_manifest_hash`. It doesn't compare files with the checkout: a failed build already stops the deploy.
- **Locally with `DEBUG` on**, `runserver` serves live files from the app folders, unhashed. With `DEBUG` off you get the copies frozen when the image was built; rebuild it to refresh them.
- `settings_test.py` uses plain storage; a test that needs the real one uses `CollectedStaticMixin` in `test_static_files.py`.
- Unhashed copies are kept on purpose: `makelab-logo.js` builds its `art_data/*.json` URLs itself.

### Image handling

`image_cropping` + `easy_thumbnails` work together: cropping defines the crop box (stored as an `"x1,y1,x2,y2"` string by `ImageRatioField`), easy_thumbnails generates sized variants. `THUMBNAIL_PROCESSORS` is configured so `crop_corners` runs before the default chain, applying the stored box to any `{% thumbnail … box=obj.cropping %}` render. Image processing requires ImageMagick (installed in the Dockerfile) and a custom `imagemagick-policy.xml` is mounted into `/etc/ImageMagick-6/policy.xml` to enable PDF processing (see issue #974).

**`image_cropping` is an in-repo fork**, not the PyPI `django-image-cropping` (which was EOL Jcrop+jQuery, Django ≤4.0). Like `sortedm2m_filter_horizontal_widget`, the top-level `image_cropping/` package is project source code and shadows/replaces the dropped dependency. Its admin widget is **Cropper.js** (vendored static, no build step): editors preview and crop client-side *before* the first save (#1299/#1269). The data layer is intentionally unchanged — `ImageRatioField` is still a `CharField` whose `deconstruct()` returns `image_cropping.fields.ImageRatioField`, so the gitignored per-environment migrations that `import image_cropping.fields` keep working and the DB column is untouched (a regression test pins this path). See `image_cropping/README.md`. To bump Cropper.js, replace the vendored `static/image_cropping/cropper.min.{js,css}` (stay on the v1.x API; v2 is a different API).

**Project hero videos / YouTube prologue:** follow `docs/PROJECT_VIDEO_PLAYBOOK.md` (no text in hero images/videos, 1600x800 loops ≤ 2.5 MB with a poster and alt text, official video on the lab YouTube channel with the logo prologue). Scripts: `scripts/video/make_hero.sh`, `scripts/video/add_prologue.sh`. The 2.5 MB is the playbook's target; the server's own limit is the 10 MB MP4 it serves after converting any upload (see Banner videos below).

### Banner videos (#1468)

An editor's banner video upload is **not** stored as `Banner.video`. `BannerAdminForm` (used by `BannerAdmin` and the project page's `BannerInline`) checks it in `clean_video` (extension and signature, at most 250 MB, then `ffprobe`: a real video stream, at most 60 s, frame at most 4096 px, landscape, not PQ HDR) and changes nothing; `save()` stores it as `Banner.video_original` under a server-generated name in `banner/videos/originals/`, sets `video_conversion_started`, and registers a job with `transaction.on_commit`. After the commit a daemon thread in that Gunicorn worker (`website/utils/banner_video_jobs.py`) converts it, one job at a time across workers (an `fcntl.flock` in the temp dir), and sets `Banner.video` to an MP4 of at most 10 MB with one `UPDATE` filtered on the banner id, the original's name and the start time, so a superseded job (new upload, "Convert again", video cleared, banner deleted) changes nothing and deletes its output. No task queue, no startup command.

- **Encoding** (`website/utils/video_utils.py`, where all the limits live): a file already H.264 `yuv420p`, at most 1920×1080 and 10 MB, is stream-copied (still strips audio and metadata such as location); anything else gets one `libx264` pass fitting inside 1600×900 (never cropped or enlarged), at most 30 fps, CRF 27 with `-maxrate min(2500, 72000/duration)` kbit/s, and one retry at three quarters of that if the result is over 10 MB. HLG HDR is tone-mapped to BT.709. Every command is an argv list with the demuxer forced from the file signature, `-protocol_whitelist file` and `-map 0:V:0` (capital V, so cover art is never picked), under `timeout -k 10 300 nice -n 10`; on failure the tail of ffmpeg's stderr is logged with paths removed. The 60 s limit has 0.5 s of slack (a real 60 s clip probes as 60.03 s).
- **The original is kept** (on success and on failure) so "Convert again from the original upload" (a banner list action) can re-run it. It is linked only from the admin, never rendered publicly (a test pins this), deleted with the banner (`pre_delete`) and when a new upload replaces it. Originals can be up to 250 MB each on the media filesystem, which is snapshotted.
- **State:** `Banner.video_status` is `converting`, `interrupted` (started over 30 minutes ago and never finished, e.g. the worker was killed), `failed` (`video_conversion_error`), `ready` or `none`; the banner list's **Video** column and a read-only row on the form show it. `Banner.objects.displayable()` leaves out a banner whose only media is an unconverted original (landing and project pages).
- **No ffmpeg** (an image built without it, or in local dev a checkout ahead of the image): an upload of at most 10 MB is stored as `video` exactly as before (and any kept original, job and error are dropped, so "Convert again" can't resurrect an older upload), a larger one is refused, the help text and the browser size check switch to 10 MB, and `/version.json` reports `"ffmpeg": false`. `validate_banner_video_size` on `Banner.video` is the 10 MB backstop for new uploads.
- **Hero markup** (`base.html`, `carousel.js`): `<source type>` follows the file (omitted for `.mov`, which Chromium would otherwise skip), only the first slide autoplays, and for a banner **with an image** (its poster) the other slides are `preload="none"` and each source is gated with `media="(prefers-reduced-motion: no-preference)"`. A banner with no image is never gated, because its paused first frame is all that can fill the hero (gated, it would be black under reduced motion or after Pause). `setVideoPlayback` lifts the gate (and calls `load()`) whenever a video is about to play, so Play works under reduced motion for every slide shown after it.
- Logs record banner ids, sizes, bitrates and timings, never file names.

### Rich text

**Fields rendered as HTML are sanitized, not trusted.** `Person.bio`, `Project.about`/`summary` and `Award.description` are cleaned in `save()` with `website.utils.html_sanitize.sanitize_rich_text` (nh3 allowlist); banner titles/captions are cleaned at render with the `sanitize_inline` template filter; free-text links go through `is_safe_link`/`safe_link`. When adding a field that a template outputs with `|safe`, sanitize it the same way and add it to `sanitize_rich_text_fields`. **Until `--dry-run` is removed from `docker-entrypoint.sh`, rows stored before save-time sanitizing are not cleaned and still render as stored;** the startup run only logs, per row, the names of the tags and attributes it would remove (fixed HTML names only, everything else as a count) to `debug.log`. A value placed inside an attribute that JS later assigns to `innerHTML` (the Cite popover's `data-content`) needs `|force_escape` on top, even if it is already a `SafeString`.

News items use `django-ckeditor`. Uploaded files via CKEditor land under `media/uploads/`, with filenames generated by `website.utils.fileutils.get_ckeditor_image_filename`.

## VSCode / Dev Container

`.devcontainer/devcontainer.json` opens VSCode inside the `website` service, installing Python, Pylance, the Django syntax extension, and djlint inside the container. The Dev Container connects as `root` (not `apache`) to avoid file-permission edits failing on WSL2. djlint is the formatter for `*.html` files under `templates/`; `**/templates/**/*.html` is associated with the `django-html` language.

## Coding conventions for this repo

- Favor simple, standard approaches over new frameworks/libraries. The
  frontend is Bootstrap + jQuery + vanilla JS; match that. Do not introduce
  React or a frontend build step unless explicitly requested.
- Accessibility is a first-class requirement: write a11y-correct markup by
  default and keep changes WCAG 2.0 AA compliant (the Pa11y service enforces
  this on UI changes).
- Document to language convention: JSDoc for JS, docstrings for Python views/
  models/management commands. Add usage examples for non-obvious logic.
- HTML/Django templates: 2-space indentation; djlint is the formatter.
- **Django template comments — `{# … #}` is SINGLE-LINE ONLY.** A `{# … #}` that
  spans multiple lines is NOT parsed as a comment; Django renders the whole thing
  (text and `#}` included) as visible page content. For any multi-line comment use
  `{% comment %} … {% endcomment %}`. This is a recurring footgun (it shipped to
  prod once as a comment printed on every award card, fixed in 2.14.2) — when
  adding or editing a `{# … #}`, confirm it stays on one line.
- Prefer clarity over cleverness; mark placeholders and TODOs clearly.
- **"Today" is `timezone.localdate()`.** Never write `timezone.now().date()`:
  that is the UTC date, which is already tomorrow from 16:00 (17:00 in summer)
  Pacific (#1479). `website/tests/test_site_date.py` fails on any `now().date()`
  in the shipped packages. Existing `date.today()` calls are site-local (Django
  sets `TZ` from `TIME_ZONE`), but tests that patch `django.utils.timezone.now`
  can't freeze them, so prefer `timezone.localdate()` in new code.

## Pull request conventions (from CONTRIBUTING.md)

- One issue per branch; branch name starts with the issue number, e.g. `335-adding-hover-to-landing-page`.
- UI changes require before/after screenshots or mockups in the PR (see issue #287 as a reference).
- Run the Pa11y a11y service before submitting any UI change.
- PRs target `master`.

## Issue conventions (labeling)

**Always apply labels when filing a GitHub issue via Claude Code** (`gh issue create --label ...`). Pick from the existing taxonomy below — most issues warrant 2–4 labels (typically one *kind* + one or more *areas*). Run `gh label list` to see the current set before creating new ones; only add a new label when nothing existing fits, and keep names/casing consistent with what's there.

The taxonomy (as of June 2026):

- **Kind:** `Bug`, `New Feature`, `Maintenance`, `Code Cleanup`, `Data Entry`, `Discuss`, `Won't Fix`, `Dependencies`, `Security`
- **Priority** (optional, maintainer's call — don't guess): `Priority: Very High` / `High` / `Medium` / `Low`
- **Effort** (optional): `Easy Fix`, `Time Consuming`
- **Backend / infra:** `Backend`, `Docker`, `Logging`, `Server Start Scripts`, `Django Upgrade`, `Testing / Test Harness`, `Rest API`, `Requires Updating Model Database`, `Needs UW CSE IT`
- **Frontend / UI:** `UI Design`, `CSS`, `Mobile`, `Accessibility`, `Navbar`, `Menu Bar`, `Footer`, `Banner`
- **Content areas / pages:** `Publications`, `Talks`, `Posters`, `Videos`, `Projects`, `Project Gallery Page`, `People`, `Member Page`, `News`, `Awards`, `Landing Page`, `FAQ Page`, `Admin`, `Sponsors`, `Grants & Funding`, `SEO`
- **Status:** `FixedNeedsToBeTestedOnTestServer`

Notes: `Awards` is for external recognitions and award content/data work; paper-level awards live on `Publication.award` (see Key model relationships) but issues about them still get `Awards` + `Publications`. Use `Grants & Funding` for proposals/funding-source tracking; `Sponsors` for sponsor logos/listings. Add `Requires Updating Model Database` whenever the work implies a schema/model change.
