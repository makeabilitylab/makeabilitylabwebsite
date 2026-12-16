# Deployment Guide

This document covers the Makeability Lab website's production infrastructure, deployment pipeline, and server administration.

## Table of Contents

- [Deployment Guide](#deployment-guide)
  - [Table of Contents](#table-of-contents)
  - [Server Overview](#server-overview)
  - [Deployment Pipeline](#deployment-pipeline)
    - [Deploying to Test](#deploying-to-test)
    - [Deploying to Production](#deploying-to-production)
    - [Database Migrations](#database-migrations-1317)
    - [What a Deploy Restarts](#what-a-deploy-restarts)
    - [Verifying Deployment](#verifying-deployment)
    - [Rolling Back](#rolling-back)
  - [Versioning](#versioning)
    - [Creating a Release](#creating-a-release)
  - [Server Configuration](#server-configuration)
    - [Configuration File](#configuration-file)
    - [Environment Variables](#environment-variables)
    - [Static Files (CSS, JS, images)](#static-files-css-js-images)
    - [Static Files vs. Dynamic Requests (Apache routing)](#static-files-vs-dynamic-requests-apache-routing)
    - [Search Engine Indexing (Sitemap & Google Search Console)](#search-engine-indexing-sitemap--google-search-console)
  - [Debugging \& Logging](#debugging--logging)
    - [Log Files](#log-files)
    - [Accessing Logs via Web](#accessing-logs-via-web)
    - [Accessing Logs via SSH](#accessing-logs-via-ssh)
    - [Windows Network Drive Access](#windows-network-drive-access)
  - [Data Management](#data-management)
    - [Uploaded Files](#uploaded-files)
    - [Database Access](#database-access)
    - [Reading a server's schema](#reading-a-servers-schema)

## Server Overview

The Makeability Lab website runs on two UW CSE servers:

| Server | URL | Purpose |
|--------|-----|---------|
| **Test** | https://makeabilitylab-test.cs.washington.edu | Staging environment for testing changes |
| **Production** | https://makeabilitylab.cs.washington.edu | Live public-facing website |

Each server has its own:
- PostgreSQL database
- File storage backend
- Log files

> **Important:** Content added to the test server does **not** affect production, and vice versa. They are completely independent environments.

## Deployment Pipeline

Deployments are automated via GitHub Actions workflows (`.github/workflows/deploycse*.yml`) running on UW CSE's self-hosted runners:

```mermaid
graph LR
    A[Push to<br/>master] --> B(deployCSETest workflow)
    B --> C[makeabilitylab-test<br/>auto-deploys]

    D[Push a tag<br/>e.g. 2.1.0] --> E(deployCSEProd workflow)
    E --> F[makeabilitylab<br/>production]
```

### Deploying to Test

Any push to `master` automatically deploys to the test server:

```bash
git push origin master
```

### Deploying to Production

Production deployments require a version tag:

```bash
git tag 2.1.0
git push --tags
```

### Database Migrations (#1317)

`website/migrations/` is committed. A model change ships with the migration
written for it on a laptop (`python manage.py makemigrations website`, inside the
container), reviewed and committed like any other code; CI fails if a model
change has no migration (`makemigrations --check`). Nothing on the servers ever
runs `makemigrations`, and the containers do not migrate on start. Each deploy
workflow migrates as steps of its own, in this order:

1. build the image, with the commit baked in as the `ML_GIT_SHA` build argument
   (#1533);
2. **ensure the database is running**: `docker compose up -d db`, only when no db
   container is running (podman-compose would otherwise replace it, because the
   deploy's `ML_GIT_SHA` changes the compose config on every deploy);
3. Preflight: settings load, the image has its static files, and the container
   user can read every file and folder of the image's code and run
   `docker-entrypoint.sh` (#1533);
4. **exit-code self-test**: a one-off `compose run` of a command that exits 42 must
   report exactly 42, or the job stops (a host whose `compose run` loses exit
   statuses would make a failed migration look green);
5. **check the new image**: a one-off container must carry this commit's SHA, which
   proves the build argument arrived and that `compose run` uses the image just
   built (#1533; skipped along with steps 4–6 by `SKIP_DEPLOY_MIGRATE`), then
   **`wait_for_db --timeout 30`** in a one-off container;
6. **`migrate_safely`** in a one-off container: `migrate` with a 3-second
   `lock_timeout`, step labels, and a failure report that names only the
   exception class, the SQLSTATE and catalog identifiers, never row data
   (the Actions log is public);
7. replace the containers (below).

If any of steps 1–6 fails, the job fails and the old container keeps serving its
own code (#1533: the servers run the code baked into each image, not the checkout,
so the deploy's checkout doesn't reach the running site). Two limits:

- The database is not protected the same way. Django commits each migration on
  its own, so a deploy that fails at its second migration leaves the first applied,
  and between a successful migrate and the swap the old code runs on the new
  schema. Hence the rule under "Rolling Back": every migration must work with the
  previous release's code.
- The protection starts with the deploy *after* the one that shipped #1533:
  during that deploy the old container still had the checkout mounted.
- How the containers come back after a host reboot (Podman's restart service, or
  a `podman-compose up` from the workspace) is not yet known; asked CSE IT on
  2026-12-16. If it is the latter after a failed deploy, the newest image would
  start on an unmigrated schema.
- The workspace still matters to two things: the `db-backup` sidecar runs
  `pg_backup.sh` from `./scripts` in the checkout, and Apache serves `/robots.txt`
  from it, so both change as soon as the checkout does.

Exit status **75** from `migrate_safely` means another session held a lock for
more than 3 seconds; the migration rolled back, so re-run the job. Anything else
is a real failure: read the step's log, fix, and push.

**Failure rehearsal:** set the variable `DEPLOY_REHEARSE_ABORT` to `true` on the
`test` environment (Settings → Environments → test) and push to `master`. Only
the -test workflow has this step. That deploy stops after migrating and before the
swap; `/version.json` on -test should still report the previous `git_sha`, which
shows the abort left the old container serving. (That it keeps its old *code* is
by construction, not observable here; a schema change would already be applied.)
Unset the variable straight after.

Both workflows share a concurrency group per server (`deploy-test`, `deploy-prod`) that never cancels a
running deploy, so two deploys never migrate at once. GitHub keeps one run pending
per group, so a newer push replaces an older pending one (the newest still deploys).

**Escape hatch:** the repository variable `SKIP_DEPLOY_MIGRATE=true` skips steps
4–6. It is safe only for a release with no new migrations; otherwise the new code
serves on a schema it doesn't match. `/version.json` reports
`"migrations_applied": false` in that state.

**Probe (run by hand):** the `deployProbe` workflow (Actions → deployProbe → Run
workflow, pick `test` or `prod`) checks the exit-code self-test and `wait_for_db` (steps 4 and 5, not the image
check) on a server's host and that
neither replaced the database container, printing pass/fail only. It has no
`actions/checkout` on purpose: the runner's workspace is the deploy checkout, which
still supplies `docker-compose.yml` and the db-backup script.
Run it before the first tag that ships these steps, and again whenever IT changes
podman or podman-compose on a host. Don't run it while a deploy to the same server
is in progress (it has its own concurrency group, so nothing stops you).

**A release with DDL** (a migration that alters a table):

- Rehearse it first on both server fixtures (CI does this for every push; see
  "Rehearsing against a server's schema" below).
- Before tagging prod, check `/version.json` on prod: `backup_ok` is `true` and
  `last_backup_at` is today (UTC). Avoid tagging between 00:00 and 01:00 UTC, when
  the day's first backup pass runs `pg_dump`.
- A leftover one-off `*_website_tmp*` container created with `--requires=db` is a
  known podman-compose failure signature after an interrupted run; ask IT to remove
  it if a deploy reports a name conflict.

**Database states:**

- Both servers already record `('website', '0001_initial')` (since 2018), so the
  committed `0001_initial` is a no-op there. Never use `--fake-initial`.
- A database with the tables but no `website.0001_initial` row (a hand-restored
  dump, say) needs `python manage.py migrate website 0001 --fake` once, then a
  normal migrate.
- An empty database (a new laptop) is built by `migrate` from scratch.

### What a Deploy Restarts

The last step of both workflows is `docker compose up -d --force-recreate`, which
replaces all three containers: the site, Postgres and the backup sidecar. The flag
is needed because `docker compose` runs podman-compose on these hosts, and its plain
`up -d` keeps the old containers when only the image was rebuilt.

- The site is down from that step until startup finishes. podman-compose removes
  the old containers before it creates the new ones, so if creating or starting
  them fails, nothing is serving until a later deploy succeeds. The image build,
  Preflight and the migrate steps run earlier, while the old site is still up.
- Postgres restarts too, so startup runs `wait_for_db` before the steps that need
  the database. It waits about 60 seconds at most, then startup continues anyway.
  Migrations have already run by then (above), so a `wait_for_db: Database not
  reachable` line in `debug.log` means only the startup data-maintenance commands
  were skipped: restart the site by re-running the deploy workflow.

### Verifying Deployment

Confirm the deployment succeeded with `/version.json`, which reports the running
build (the `/logs/buildlog.txt` URL this section used to point at now 404s — see
"Log Files" below):

```bash
curl -s https://makeabilitylab-test.cs.washington.edu/version.json | python3 -m json.tool
```

- `git_sha` is the commit the running container's image was built from. On the
  servers it is the full 40-character SHA, baked into the image as the `ML_GIT_SHA`
  build argument (#1459, #1533); elsewhere it is the short SHA, so compare by prefix.
- `version` comes from the same image's code, so it agrees with `git_sha`: the
  servers no longer mount the checkout over `/code` (#1533).
- `static_manifest_hash` shows which static files are live. It comes from inside the
  image and should equal the hash on the `PREFLIGHT OK` line of that deploy's log.
- `migrations_applied` is `true` when the database has every migration the running
  code ships, `false` when it doesn't (the deploy's migrate step was skipped or
  failed), and `null` when the database could not be asked. Cached for a minute.

`git_sha` equal to the commit you pushed proves the running container was created
by that deploy, from an image built from that commit (#1533). If a CSS, JS or image file changed, a matching `static_manifest_hash`
also proves that the new image is running. `static_serving` should read `"app"`; `"legacy: ..."` means the image was
built without WhiteNoise. **`built_at` proves nothing**: it is the container's start
time, and it has read fresh while the host served stale code. The build log is the
workflow run's log
in the repository's GitHub Actions tab (`gh run list --workflow=deploycse-test.yml`).

### Rolling Back

Revert the merge commit on `master` and push: that deploys the previous code to the
test server, static files included, because they are part of the image. If a tagged
release is bad, tag the revert. Nothing on the servers has to be changed by hand.

A revert does **not** undo a migration that already ran: the schema stays migrated
and the previous code runs on it. So every migration must leave a schema the
previous release's code still works on (add a nullable column before code uses it,
stop using a column a release before dropping it). Undoing one is a new migration.

### Image dependency: ffmpeg (banner videos, #1468)

The image installs Debian's `ffmpeg` package (which also provides `ffprobe`) to
convert uploaded banner videos. It grows the image by about 560 MB, and the first build after
it was added is slow, because the new `apt` layer invalidates the cached `pip`
layer.

`/version.json` reports `"ffmpeg": true` when both tools are on the image's
PATH. `false` means the image was built without ffmpeg (or, in local dev, the
mounted checkout is ahead of the image); the site still works, but banner video uploads
over 10 MB are refused, and smaller ones are served as uploaded, until the image
is rebuilt. Locally, rebuild with `./run-docker-local-dev.sh --build`.

After a deploy that changes this, check on the test server before tagging:

- `/version.json` shows the new version and `"ffmpeg": true`;
- in `/admin`, upload a banner video: the banner list's **Video** column reads
  `converting…`, then the converted size (reload to see it change);
- uploads of about 100, 200 and 250 MB succeed through the CSE proxy (its body
  limit and timeouts are not in this repo), on campus and on a slower
  connection. If they fail below 250 MB, lower `MAX_UPLOAD_BYTES` in
  `website/utils/video_utils.py` or raise the Gunicorn worker timeout.

## Versioning

We use [Semantic Versioning](https://semver.org/) for production releases.

| Change Type | Version Component | Example |
|-------------|-------------------|---------|
| **First release** | Start at 1.0.0 | `1.0.0` |
| **Bug fixes**, minor patches | Increment PATCH (third digit) | `1.0.0` → `1.0.1` |
| **New features** (backward compatible) | Increment MINOR (second digit) | `1.0.1` → `1.1.0` |
| **Breaking changes** | Increment MAJOR (first digit) | `1.1.0` → `2.0.0` |

View current and past versions on the [Releases page](https://github.com/makeabilitylab/makeabilitylabwebsite/releases).

### Creating a Release

1. Ensure all changes are merged to `master` and tested on the test server
2. Confirm the Python test suite passes locally:

   ```bash
   docker exec makeabilitylabwebsite-website-1 python manage.py test website --settings=makeabilitylab.settings_test
   ```

   (See [Running the Test Suite](../CONTRIBUTING.md#running-the-test-suite) in `CONTRIBUTING.md` for what the suite covers and how to add to it.)

3. Determine the appropriate version number based on the changes
4. Create and push the tag:

   ```bash
   git tag 2.1.0
   git push --tags
   ```

5. Verify the deploy landed via [`/version.json`](https://makeabilitylab.cs.washington.edu/version.json), as described in [Verifying Deployment](#verifying-deployment)

## Server Configuration

The production server was configured by UW CSE's IT team (Jason Howe).

### Configuration File

Django reads database credentials and secret keys from `config.ini`. This file:
- Is **not** stored in Git (for security)
- Is mounted as a Docker volume on the production server
- Contains PostgreSQL connection strings and Django secret keys

**The servers will not start without two `[Django]` options.** When `DJANGO_ENV`
is `PROD` or `TEST`, `settings.py` raises `ImproperlyConfigured` unless
`config.ini` sets both:

- `SECRET_KEY` — a real, private key. The fallback key in `settings.py` is in
  this public repository, so it is rejected on the servers even if copied into
  `config.ini`. A literal `%` in the value must be written `%%`.
- `ALLOWED_HOSTS` — comma-separated hostnames the site answers to, e.g.
  `makeabilitylab.cs.washington.edu`.

Both deploy workflows run a **preflight** step (`scripts/preflight_settings.py`)
that loads the settings in a throwaway container before replacing the running
site. A config that fails this check turns the deploy job red, with the reason
in that run's GitHub Actions log. The log is public, so the reason names the
setting and the kind of error but never shows a value. The same step checks
that the new image has its static files (see
[Static Files](#static-files-css-js-images)).

When the preflight fails, the running container is not replaced and keeps
answering on its own image's code (#1533). It does read the same `config.ini`
from the host, though, so a bad config breaks it at its next restart. Fix the
config (or revert) and redeploy soon. If the preflight step itself ever misbehaves and blocks deploys,
set the repository variable `SKIP_DEPLOY_PREFLIGHT` to `true` to bypass it.

Local development has no such requirement and falls back to dev defaults. To
check a server's file from `recycle` without printing the key:

```bash
grep -cE '^(SECRET_KEY|ALLOWED_HOSTS) *[=:]' /cse/web/research/makelab/secret/config.ini       # expect 2
grep -cE '^(SECRET_KEY|ALLOWED_HOSTS) *[=:]' /cse/web/research/makelab/secret/config-test.ini  # expect 2
```

**`DEBUG` is always off on the servers.** When `DJANGO_ENV` is `PROD` or `TEST`,
`resolve_debug()` in `settings.py` returns False and ignores any `DEBUG` option in
`config.ini`, so the test site behaves like production: branded 404 and 500
pages, no browsable API, no debug toolbar, and the file log at INFO. Tracebacks
of server errors are in `debug.log` (read it over SSH, below).

**Google Analytics loads on production only**, gated on `DJANGO_ENV=PROD` (the
`google_analytics` context processor), not on `DEBUG`, so test-site, local and CI
traffic is never counted. `docker-compose.yml` defaults `DJANGO_ENV` to `TEST`,
so a production container started without the variable would silently drop the
tag, and Search Console ownership rests on it (see below). After a production
deploy, check that `/version.json` reports `"environment": "PROD"` and that a
page's source contains `googletagmanager`.

### Environment Variables

Production-specific settings are configured in `settings.py` using values from `config.ini`. Local development uses different defaults specified in `docker-compose-local-dev.yml`.

Two switches come from GitHub Actions variables instead, so they can be flipped without a commit: set the variable (per deploy environment, `test` or `prod`, or for the whole repository), then redeploy. The deploy workflows pass each one to the container as an `ML_`-prefixed environment variable.

| Variable | Default | Effect |
|---|---|---|
| `DISABLE_LOGIN_THROTTLE` | empty (throttle on) | `true` turns admin login throttling off; see `docs/ADMIN_USERS_AND_GROUPS.md`. |
| `PROJECT_INACTIVITY_PAST_ENABLED` | empty (rule off) | `true` shows a project with no end date as Past after 365 days without activity (#1473). Before turning it on, review Admin > Data Health > "Projects past by inactivity", which lists the projects that would go Past, and tick "Keep active" on any that are still alive. |

To try the inactivity rule locally, `docker-compose-local-dev.yml` passes `ML_PROJECT_INACTIVITY_PAST_ENABLED` through from your shell (empty, so off, by default). Export it, then recreate the website container:

```bash
export ML_PROJECT_INACTIVITY_PAST_ENABLED=true   # or prefix the next command with it, for one run
docker-compose -f docker-compose-local-dev.yml up -d website
```

`docker-compose restart` does not re-read the environment, so use `up -d`; `unset` the variable and run `up -d website` again to turn the rule back off. Don't put it in a `.env` file: `.env` is not gitignored in this repo.

### Static Files (CSS, JS, images)

The app serves these itself (#1528), so each deploy carries the files that match its code:

1. The `Dockerfile` runs `collectstatic` while building the image, into `/staticfiles`. Every file is kept under its own name and under a content-hashed one, plus gzipped copies.
2. The preflight fails the deploy if that folder has no usable manifest (`staticfiles.json`) or WhiteNoise isn't installed. It doesn't compare the files with the checkout: the image is built from the checkout one step earlier, and a failed build stops the deploy.
3. WhiteNoise (inside Gunicorn) serves the folder at `/assets/`. Pages link to the hashed names, which browsers cache for good; a changed file gets a new name.

Things to know:

- **A stylesheet that references a missing file fails the build**, and with it the deploy, while the old site keeps running. The error names the stylesheet and the file. Django also rewrites `url()` inside CSS comments, so a made-up path in a comment fails the build as well.
- **`/static/` is not ours any more.** On both servers Apache answers it from an old folder that deploys don't update. Nothing on the site should link there. It was the fallback when an old image ran a newer checkout (`static_serving: "legacy: ..."`), which can't happen on the servers since #1533; leave the alias in place until that fallback is retired.
- **After a deploy, a tab that was already open** can request a hashed file that no longer exists and get a 404 until it is reloaded. So can another site that stored an image's hashed URL, such as a link preview, once that image changes.
- **Disk:** the collected files add about 34 MB to each image built from a changed checkout, and the deploys don't remove old images.
- The list of collected files is public at `/assets/staticfiles.json`.

### Static Files vs. Dynamic Requests (Apache routing)

On both servers, Apache sits in front of the Django container. It serves `/media/` (except `/media/publications/`, which Django answers), `/static/` (an old copy, see above) and any URL that maps to a **real file** directly, and **proxies to Django** (over plain HTTP) everything else, `/assets/` included. This has a few non-obvious consequences:

- **`/robots.txt` is a static file** — it is the top-level [`robots.txt`](../robots.txt) committed in the repo root, served by Apache from the project checkout. To change crawler rules or the advertised sitemap, edit that file and deploy. A Django view/route for `/robots.txt` would be dead code on the servers (it only runs under local `runserver`, which diverges from production).
- **`/sitemap.xml` is dynamic** — no such file exists, so Apache proxies it to Django's `django.contrib.sitemaps` (see `website/sitemaps.py`), which builds the XML from the database on each request.
- **Django sees requests as HTTP, not HTTPS.** Apache terminates TLS and proxies to Django over plain HTTP, so `request.scheme` is `http`. Any code that builds absolute URLs from the request (e.g. the sitemap) must force `https` explicitly — the sitemaps do this via `protocol = "https"`.
- **The test server is never indexed.** Apache stamps `X-Robots-Tag: noindex, nofollow` on every response from the test host, so staging stays out of search engines regardless of its `robots.txt`. (Production pages carry no such header — verify with `curl -sI https://makeabilitylab.cs.washington.edu/ | grep -i x-robots-tag`, which should return nothing.)

### Search Engine Indexing (Sitemap & Google Search Console)

The production sitemap is **dynamically generated from the database** (`website/sitemaps.py`, served at [`/sitemap.xml`](https://makeabilitylab.cs.washington.edu/sitemap.xml)) and advertised in the repo-root [`robots.txt`](../robots.txt). New people, news items, publications, projects, etc. appear in it **automatically** — there is nothing to regenerate or re-upload when content changes. (Sitemap/robots work landed in #1252; the related prod-deploy stall it surfaced is #1313.)

**Quick health check** (anytime — all should be true):

```bash
curl -sI https://makeabilitylab.cs.washington.edu/sitemap.xml | head -1   # 200, served by Django (WSGIServer)
curl -s  https://makeabilitylab.cs.washington.edu/robots.txt              # allow-all + a "Sitemap:" line
curl -s  https://makeabilitylab.cs.washington.edu/sitemap.xml | grep -c '<loc>'  # count of URLs (~700+)
```

The `X-Robots-Tag: noindex` that the sitemap *file* returns is intentional and harmless — it keeps the XML out of search results without affecting the URLs listed inside.

#### Current status: already registered & verified

The production site is **already a verified property** in Google Search Console (`https://makeabilitylab.cs.washington.edu/`, URL-prefix), with the `sitemap.xml` **submitted on 2026-06-17** ("Sitemap submitted successfully — Google will periodically process it and look for changes"). Ownership was verified via the site's **pre-existing Google Analytics property** (the Analytics snippet served on every page), so no verification file lives in the repo. **You do not need to re-do any of the steps below** under normal operation — see "Ongoing maintenance" for what little there is. The steps are retained only for re-setup (e.g. registering a new property or recovering after the Search Console / Analytics account access is lost).

#### Setting up from scratch (only if re-registering)

You only do this once per property (not per content change):

1. Go to [Google Search Console](https://search.google.com/search-console) → **Add property** → **URL prefix** (not *Domain* — that needs a DNS record we can't add for `cs.washington.edu`).
2. Enter `https://makeabilitylab.cs.washington.edu/` exactly.
3. **Verify ownership.** Easiest if it works: the **Google Analytics** method (prod already serves an Analytics snippet). Otherwise use the **HTML file** method — commit Google's `google<token>.html` to the **repo root** (Apache serves it statically, exactly like `robots.txt`) and ship it to prod with a SemVer tag, then click *Verify*. **Leave the verification asset (GA snippet or HTML file) in place permanently** — removing it un-verifies the property.
4. In the left sidebar → **Sitemaps** → enter `sitemap.xml` → **Submit**. Status moves to *Success* once Google fetches it.

#### Ongoing maintenance: essentially none

- **Per new person / news item / publication: do nothing.** The dynamic sitemap updates itself and Google re-crawls `/sitemap.xml` on its own schedule (days–weeks).
- **Re-submit only if** the sitemap URL changes or you restructure the site's URL scheme.
- **Optional:** glance at Search Console's *Pages* (indexing) report ~quarterly for crawl errors, or use *URL Inspection → Request Indexing* to fast-track an important new page.

## Debugging & Logging

### Log Files

Not all logs live in the same place. Only the Django application log is on the
shared CSE filesystem, and it is the only one we can still read directly. The
build and web-server logs live on the Docker host (`grabthar` / `docker-test2`),
which we can't SSH into.

> **The web `/logs/` URL is gone.** It used to expose these files over HTTP.
> Every path under it now 404s on both prod and test (verified 2026-07-28): the
> response comes back as `Server: gunicorn` with Django's custom 404 template,
> meaning Apache has no `/logs/` alias any more and the request falls through to
> Django. It is not coming back — web access to logs is no longer needed and UW
> CSE IT has trouble maintaining it. Use SSH.

| Log | Description | Where to find it |
|-----|-------------|------------------|
| `debug.log` | Django application logs | **On the shared filesystem** — read via SSH (see below). A single file: no rotated copies are kept (see "Log size and rollover" below). |
| `buildlog.txt` | Deployment build output | **Not on the shared filesystem** (so *not* under `www/`). It lives on the Docker host and is emailed to maintainers on every push — **that email is the only copy you can get.** |
| `httpd-access.log` | HTTP request logs | On the Docker host — **not reachable**; ask UW CSE IT if you need it. |
| `httpd-error.log` | HTTP error logs | On the Docker host — **not reachable**; ask UW CSE IT if you need it. |

#### Where `debug.log` is written, and what happens if that fails (#1283)

The path is derived in `makeabilitylab/settings.py`:

```
LOG_DIR  = $ML_LOG_DIR, defaulting to <BASE_DIR>/media   # /code/media in the container
LOG_FILE = $LOG_DIR/debug.log                            # /code/media/debug.log
```

`LOG_DIR` must stay inside `MEDIA_ROOT`, because that is the directory bind-mounted
out to the shared CSE filesystem — it's what makes `debug.log` readable over SSH at
`/cse/web/research/makelab/www/debug.log` (prod) and `www-test/debug.log` (test).

Note that `MEDIA_ROOT` is a **web-served** tree, so keep the log conservative:
we log at INFO rather than DEBUG whenever `DEBUG` is off (always, on both
servers), and nothing personal or sensitive should ever be written to it. Log
database ids rather than names.

#### Log size and rollover

The log is **one file with no rotated copies** (`backupCount=0` in
`_file_log_handler`). It lives in the web-served media tree, so it is kept to
one file under one fixed name. When `debug.log` reaches 30 MiB the concurrent
handler truncates it in place and starts again. That means each rollover drops
the whole history at once (retained history now cycles between 0 and 30 MiB,
where six 5 MiB copies used to keep it between 30 and 35 MiB): if you need
older records, copy the file off over SSH before it fills. (Under the degraded
stdlib fallback, `log_rotation: "RotatingFileHandler"` on `/version.json`, the
file never rolls over and keeps growing.)

Earlier configurations kept six copies, `debug.log.1` to `debug.log.6`. The
`tidy_rotated_logs` management command, run first in `docker-entrypoint.sh` on
every container start, **deletes** any `debug.log.<n>` it finds next to
`debug.log`. It touches nothing else, reports only counts, and never stops the
container from starting; a file it cannot remove is reported as a WARNING in
`debug.log`. To keep the old copies, copy them off the shared filesystem over
SSH before deploying.

- **`ML_LOG_DIR`** is an optional environment override for hosts that don't use
  `/code`. It is **not set** on prod, test, or local dev, and shouldn't need to
  be. If you point it outside `MEDIA_ROOT`, the log stops being bind-mounted to
  the shared filesystem and you lose SSH access to it — which, with no shell on
  these servers, means losing all access. Only do that if you also arrange a
  mount for the new location.
- **If the log directory can't be created or written**, Django does *not* crash
  (it used to: `LOGGING` is evaluated at `django.setup()`, so a bad path killed
  startup before a single request). The file handler degrades to a `NullHandler`
  instead — meaning the server runs fine but **writes no logs at all**.

Because a degraded state is otherwise invisible (there is no console access on
these servers), it is surfaced two ways:

1. **`/version.json`** → `"log_to_file": false` and `"log_file": "<path that failed>"`.
2. **The `/admin/` dashboard** → a warning callout, shown to superusers only.

### Verifying logging after a deploy

`log_to_file: true` only means the *directory* was writable at startup, so check
both the flag and that records are actually landing on disk:

```bash
HOST=https://makeabilitylab-test.cs.washington.edu   # or the prod host
curl -s $HOST/version.json | python3 -m json.tool
# expect: "log_to_file": true, "log_file": "/code/media/debug.log",
```

First make sure this is the new build ([Verifying Deployment](#verifying-deployment)).
Then confirm records are really being written (this has to be
SSH; there is no web path to the log):

```bash
ssh makelab1                                          # or makelab2 / recycle
ls -l /cse/web/research/makelab/www-test/debug.log     # www/ for prod
tail -5 /cse/web/research/makelab/www-test/debug.log   # timestamps after the deploy
```

There is only the one file. If it reached 30 MiB around the deploy, it was
truncated and the start of the container-start sequence may be gone.

### Reading `debug.log` over SSH

This is the only way to read the application log. SSH access is read-mostly: you
can read the shared CSE filesystem, but there is no Docker or `manage.py` access
on the hosts that run the stack.

1. SSH to a host with the shared filesystem mounted:

   ```bash
   ssh makelab1     # or makelab2, or recycle.cs.washington.edu
   ```

2. Navigate to the log directory:

   ```bash
   # Test server
   cd /cse/web/research/makelab/www-test

   # Production server
   cd /cse/web/research/makelab/www
   ```

3. View recent log entries:

   ```bash
   # Last 100 lines
   tail -n 100 debug.log

   # Save to file
   tail -n 100 debug.log > last100lines.log

   # Follow log in real-time
   tail -f debug.log
   ```

   To pull the log down to your machine for analysis:

   ```bash
   scp jonf@recycle.cs.washington.edu:/cse/web/research/makelab/www/debug.log ~/Downloads/prod-debug.log
   ```

### Windows Network Drive Access

If you have Windows directory mapping configured, logs are accessible at:

```
O:\cse\web\research\makelab\www        # Production
O:\cse\web\research\makelab\www-test   # Test
```

## Data Management

### Uploaded Files

Files uploaded via the Django admin (publications, talks, images, etc.) are stored in the `/media` folder:

| Server | Path |
|--------|------|
| Test | `/cse/web/research/makelab/www-test/media` |
| Production | `/cse/web/research/makelab/www/media` |

To browse uploaded files:

```bash
ssh recycle.cs.washington.edu
cd /cse/web/research/makelab/www/media  # or www-test for test server
ls -la
```

### Database Access

The production PostgreSQL database runs on `grabthar.cs.washington.edu`.

> **Note:** Direct database access is rarely needed. In the uncommon case you need to query PostgreSQL directly, you must connect through `recycle.cs.washington.edu`:

```bash
ssh recycle.cs.washington.edu
# Then connect to PostgreSQL from there
```

For routine data management, use the Django admin interface instead.

### Reading a server's schema

There is no shell on the Docker host and no network path to its Postgres, so a
server's actual schema is read from inside the site (#1492):

1. Log in to `/admin/` as a **superuser** on the server (test or production).
2. Open the **Data Health dashboard** (linked from the admin home page), then
   **Schema report** (`/admin/data-health/schema/`).

The page lists how the database differs from the `website` models, in both
directions: missing and extra tables and columns, type, nullability and
default differences, primary keys not generated as identity columns, missing
and extra indexes and constraints (matched by the columns they cover, not by
name), foreign keys pointing elsewhere, and any model construct the report
cannot compare. It also shows the `website` rows of `django_migrations`,
whether the server's `website/migrations/` directory exists and is writable,
whether the site's database role is a superuser, and which tables that role does
not own (a migration's `ALTER TABLE` needs one or the other; the JSON's
`privileges` section, booleans only, no role names).

**Download full schema (JSON)** returns `schema-report-<env>-<date>.json`, built
in memory and sent only to your browser (nothing is written on the server). It
holds every table in the `public` schema, for all apps: columns (type,
nullability, default, identity, collation), constraints with their definitions,
indexes with their definitions, the names of sequences and views, the diff,
every app's `django_migrations` rows and the migration names on disk. Versions
are under `meta`, so two servers' files can be compared with any JSON diff tool
outside that key. `meta` holds the server's exact PostgreSQL build, so **never
attach a raw download anywhere public**: turn it into a fixture first
(`python3 -I scripts/schema_report_to_sql.py fixture <file>`), which strips
`meta` and the timestamps.

What the diff does **not** compare (the raw definitions are in the download):
a foreign key's `ON DELETE` action, deferrability and `NOT VALID` state, and
index `INCLUDE` columns beyond reporting the index as different. Indexes are
matched on columns, operator class, uniqueness, predicate, access method,
sort direction, nulls ordering and validity; an invalid index is marked
`-- INVALID` in its entry.

One entry is expected on servers where `fix_sortedm2m_columns` repaired a
sortedm2m through table: that command adds `sort_value` with `DEFAULT 0`, so
each such table shows a `default` entry for `sort_value` (database `0`). It is
accurate and harmless.

If the migration files cannot be read at all, the page says so (and the JSON
has `migrations.loader_error`, an exception class); the directory facts are
still shown. A broken dependency graph does not count: the files are listed
without building it.

It contains **no row data**, but column defaults, check definitions and index
predicates are SQL and can contain literal values. **Read the file before
attaching it anywhere public**, such as a GitHub issue.

### Rehearsing against a server's schema (#1317)

A downloaded report is enough to rebuild that server's schema, without any row
data, in a throwaway database, so a migration can be tried on a faithful
replica before it ships:

```bash
# 1. Turn the download into a fixture that is safe to commit: structure and
#    migration names only. meta (which describes the server) is dropped and
#    timestamps are nulled. -I: the download is untrusted.
python3 -I scripts/schema_report_to_sql.py fixture ~/Downloads/schema-report-test-2026-12-05.json \
  > website/tests/fixtures/schema/test-2026-12-05.json

# 2. Build the replica and check it is faithful (the replica's own report must
#    match the fixture). Needs Django and a Postgres superuser via PG* variables.
PGHOST=localhost PGUSER=admin PGPASSWORD=password PGDATABASE=makeability \
  python scripts/rehearse_schema.py website/tests/fixtures/schema/test-2026-12-05.json

# 3. Rehearse a deploy step on it (after the same faithfulness check), and print
#    the diff from the models afterwards.
... python scripts/rehearse_schema.py website/tests/fixtures/schema/test-2026-12-05.json \
  --run "migrate_safely"
```

`schema_report_to_sql.py` never pastes text from the report into SQL. It
rebuilds tables, constraints and indexes from the report's structured fields,
accepts only allowlisted types and defaults, and refuses anything else (views,
partial indexes, generated columns, ...) with a message naming the table.
`rehearse_schema.py` also loads the replica as a non-superuser role, in a
database named `schema_rehearsal_<random>` that it drops at the end. It never
touches the `makeability` database. Before any `--run` step it checks that the
replica matches the fixture, and stops if it doesn't. The CI `test` job
round-trips every committed fixture on each push and PR, then runs the deploy's
`migrate_safely` step on the replica, so every committed migration is rehearsed
against both servers' schemas before it ships.

The two committed fixtures (`test-2026-12-05.json`, `prod-2026-12-15.json`) are
frozen: they hold the `website` migration names each server generated for itself
before migrations were committed. `website/tests/test_migration_names.py` fails if
a committed migration reuses one of those names (Django would skip it on that
server as already applied). Never refresh those files in place; add a new file
for a newer snapshot.

The startup command `add_missing_model_columns` shares the report's column
comparison and logs type and nullability drift to `debug.log`; when it only
warned, its last line reads `nothing to add; N drift warnings (not repaired)`.
