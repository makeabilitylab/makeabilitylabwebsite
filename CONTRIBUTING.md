# Contributing to the Makeability Lab Website

This document outlines how to set up your local development environment and our process for submitting changes.

## Table of Contents

- [Contributing to the Makeability Lab Website](#contributing-to-the-makeability-lab-website)
  - [Table of Contents](#table-of-contents)
  - [Prerequisites](#prerequisites)
  - [Docker Installation](#docker-installation)
    - [MacOS](#macos)
    - [Windows (WSL2)](#windows-wsl2)
  - [Running the Website](#running-the-website)
  - [Opening the Project in VSCode (WSL2)](#opening-the-project-in-vscode-wsl2)
    - [Prerequisites](#prerequisites-1)
    - [Option 1: Open in the Dev Container (Recommended)](#option-1-open-in-the-dev-container-recommended)
    - [Option 2: Edit on the WSL2 Filesystem (Lightweight Alternative)](#option-2-edit-on-the-wsl2-filesystem-lightweight-alternative)
  - [Shutting Down](#shutting-down)
  - [Creating a Superuser](#creating-a-superuser)
  - [Adding Content](#adding-content)
  - [Development Workflow](#development-workflow)
  - [Running the Test Suite](#running-the-test-suite)
    - [When to add a test](#when-to-add-a-test)
    - [Troubleshooting](#troubleshooting-tests)
    - [Continuous integration](#continuous-integration)
    - [Test coverage](#test-coverage)
  - [Accessibility Testing](#accessibility-testing)
    - [Running Accessibility Checks](#running-accessibility-checks)
    - [Configuring Tests](#configuring-tests)
  - [Pull Request Guidelines](#pull-request-guidelines)
  - [Troubleshooting](#troubleshooting)

## Prerequisites

* [Git](https://git-scm.com/)
* [Docker Desktop](https://www.docker.com/get-started)

## Docker Installation

### MacOS

1.  **Install Docker:** Download and install [Docker Desktop](https://www.docker.com/get-started). Run `docker version` in your terminal to verify it is running.
2.  **Clone the Repository:**
    ```bash
    git clone https://github.com/jonfroehlich/makeabilitylabwebsite.git
    cd makeabilitylabwebsite
    ```
3.  **Build the Image:**
    ```bash
    docker build . -t makelab_image
    ```
    *Note: This may take 2-3 minutes.*
4.  **Run the Container:**
    ```bash
    docker-compose -f docker-compose-local-dev.yml up
    ```
    To run in detached mode (background), add the `-d` flag: `docker-compose -f docker-compose-local-dev.yml up -d`.
5. Don't forget to create a local superuser to create content (see below).

### Windows (WSL2)

If you dev on Windows, you should use [WSL2](https://docs.microsoft.com/en-us/windows/wsl/install) for better performance and Linux kernel compatibility.

1.  **Install WSL2**
    * Follow the [WSL2 installation guide](https://learn.microsoft.com/en-us/windows/wsl/install)
2.  **Install Docker:**
    * Install [Docker Desktop for Windows](https://docs.docker.com/desktop/windows/install/).
    * Enable "Use the WSL 2 based engine" in Docker Settings > General.
    * Under **Resources > WSL Integration**, enable integration for your Linux distro (e.g., Ubuntu).
3.  **Clone the Repository (Inside WSL):**
    Open your Linux shell and run:
    ```bash
    git clone https://github.com/makeabilitylab/makeabilitylabwebsite.git
    cd makeabilitylabwebsite
    ```
4.  **Set Permissions:**
    Run the following to ensure Docker can execute scripts and write to folders:
    ```bash
    chmod 755 docker-entrypoint.sh
    chmod 777 media
    chmod -R 777 website/
    ```
5.  **Build and Run:**
    ```bash
    docker build . -t makelab_image
    docker-compose -f docker-compose-local-dev.yml up
    ```
6. **(Optional) Map WSL filesystem to Windows**

   Press `Win + R`, type `\\wsl$`, find your Linux distro folder, right-click → **Map Network Drive**. This lets you browse Linux files from Windows Explorer.

7. Don't forget to create a local superuser to create content (see below).

## Running the Website

After initial setup, start the development server with:

```bash
docker-compose -f docker-compose-local-dev.yml up
```

Or use the convenience script:

```bash
./run-docker-local-dev.sh
```

The site will be available at [http://localhost:8571](http://localhost:8571).

> **Note:** You don't need to rebuild the image unless you modify `Dockerfile` or `requirements.txt`. Code changes are reflected automatically.

> **CSS and JS edits not showing up?** They are live only with `DEBUG` on, which is the default here (`docker-compose-local-dev.yml` sets `DJANGO_ENV=DEBUG`). A `DEBUG` value in your `config.ini` takes precedence. With `DEBUG` off, the site serves the copies made when the image was built, so rebuild it (`docker-compose -f docker-compose-local-dev.yml up --build`) to refresh them. If you have a `static/` folder at the top of the repo, it is left over from an older setup and can be deleted.

## Opening the Project in VSCode (WSL2)

> **Why launch from WSL matters:** On Windows, your code lives inside the WSL2 Linux filesystem, but VSCode runs on Windows. If you open the project from Windows Explorer or via `\\wsl$`, VSCode reads files across the Windows↔Linux boundary, which is slow and can silently break file watching (so live reload may not fire). The fix is to launch VSCode *from inside WSL2* so its backend runs on the Linux side, right next to your code.

This repo ships a **Dev Container** config (`.devcontainer/devcontainer.json`), so VSCode can open the project *inside* the running website container with Python IntelliSense, Django syntax highlighting, and template formatting all preconfigured. **This is the recommended workflow** (Option 1 below). Option 2 is a lighter-weight alternative for quick edits when you don't need container-aware IntelliSense.

### Prerequisites

Install these two VSCode extensions (VSCode usually prompts you for the WSL one automatically the first time you run `code .` from WSL):

* **WSL** (`ms-vscode-remote.remote-wsl`) — runs VSCode's backend inside your WSL2 distro.
* **Dev Containers** (`ms-vscode-remote.remote-containers`) — lets VSCode open/reopen the project inside the Docker container.

You do **not** need to install Python, Pylance, the Django extension, or djlint yourself—the Dev Container installs them automatically *inside the container* (see below).

### Option 1: Open in the Dev Container (Recommended)

This runs VSCode's backend inside the `website` container, so the integrated terminal, Python interpreter, debugger, and IntelliSense all use the container's exact environment and installed packages.

1. **Open a WSL2 terminal** and navigate to the repo where you cloned it *inside* WSL (somewhere under your Linux home like `~/`, **not** under `/mnt/c/...`):

   ```bash
   cd makeabilitylabwebsite
   ```

2. **Launch VSCode from WSL:**

   ```bash
   code .
   ```

   Confirm the green badge in the **bottom-left corner** reads **`WSL: Ubuntu`** (or your distro's name). If it doesn't, you've opened the Windows-side copy—close the window and re-run `code .` from the WSL shell.

3. **Reopen in the container.** VSCode detects `.devcontainer/devcontainer.json` and pops a notification: **"Reopen in Container."** Click it. (Missed the popup? Open the Command Palette with `Ctrl+Shift+P` and run **Dev Containers: Reopen in Container**.)

4. VSCode now starts the `website` service (and the `db` it depends on) from `docker-compose-local-dev.yml`, opens `/code` as the workspace, and **on first creation** automatically:
   * installs Pylance, the Django extension (`batisteo.vscode-django`), and djlint *inside the container*;
   * sets djlint as the formatter for Django/HTML templates;
   * runs `git config --global --add safe.directory /code` to prevent the Git "dubious ownership" error.

5. The site comes up at [http://localhost:8571](http://localhost:8571) as usual. Edits reflect live (the project is mounted at `/code`), and IntelliSense now resolves against the container's Python.

> **Tip:** To switch back to plain host-side editing, run **Dev Containers: Reopen Folder Locally** from the Command Palette. To re-enter the container later, it's **Dev Containers: Reopen in Container** again.

### Option 2: Edit on the WSL2 Filesystem (Lightweight Alternative)

Skip the container and edit directly on the WSL2 side. Faster to open, but VSCode uses your **WSL2 host's** Python, so IntelliSense won't see packages installed only inside the container.

1. From a WSL2 terminal in the repo, run `code .` (confirm the `WSL: Ubuntu` badge as above) and **dismiss** the "Reopen in Container" prompt.

2. Start the site from VSCode's integrated terminal:

   ```bash
   docker-compose -f docker-compose-local-dev.yml up
   ```

3. Visit [http://localhost:8571](http://localhost:8571). Because the project is mounted into the container (`.:/code`), your edits are reflected immediately—no rebuild required.

> **Tip:** To get a plain shell inside the running container (e.g., to run `manage.py` commands) without using the Dev Container, use:
> ```bash
> docker exec -it makeabilitylabwebsite-website-1 bash
> ```
> Depending on your Docker Compose version the name may use underscores: `makeabilitylabwebsite_website_1`. This is the same container referenced in [Creating a Superuser](#creating-a-superuser).

## Shutting Down

To stop the containers:

```bash
docker-compose down
```

**Important:** Without this command, containers persist in the background even after closing your terminal, keeping port 8571 occupied.

## Creating a Superuser

A superuser account is required to access the Django admin interface and add content.

1. With containers running, open a new terminal

2. Access the website container:

   ```bash
   docker exec -it makeabilitylabwebsite_website_1 bash
   ```

   > **Note:** Depending on your Docker/Compose version, the container name may use a hyphen instead of underscore: `makeabilitylabwebsite-website-1`

3. Create the superuser:

   ```bash
   python manage.py createsuperuser
   ```

4. Follow the prompts to set username, email, and password

5. Exit the container:

   ```bash
   exit
   ```
## Adding Content

1. Navigate to the Django admin interface: [http://localhost:8571/admin](http://localhost:8571/admin)

2. Log in with your superuser credentials

3. Under the **WEBSITE** header, select the content type you want to add (Publications, People, Projects, etc.)

4. Click **ADD** in the upper right corner

5. Fill in the required fields and save

> **Tip:** Only add content needed for the issue you're working on—this saves time during development.

## Development Workflow

1. **Find or create an issue**

   Browse [existing issues](https://github.com/makeabilitylab/makeabilitylabwebsite/issues) or create a new one. Assign yourself to the issue you'll work on.

2. **Create a feature branch**

   Branch names should be descriptive and reference the issue:

   ```bash
   git checkout -b 335-adding-hover-to-landing-page  # for issue #335
   ```

   Each branch should address a single issue.

3. **Make your changes**

   Write code, test locally, and commit with clear messages.

4. **Submit a pull request**

   Push your branch and open a PR against `master`. PRs undergo code review and local testing before merging.

## Running the Test Suite

The Python test suite lives in the `website/tests/` package (one `test_*.py` module per concern — Django auto-discovers them) and runs inside the website container:

```bash
docker exec makeabilitylabwebsite-website-1 python manage.py test website --settings=makeabilitylab.settings_test
```

**Always pass `--settings=makeabilitylab.settings_test`** (see [Troubleshooting tests](#troubleshooting-tests) for why). The same command runs automatically in CI on every push to `master` and every PR — see [Continuous integration](#continuous-integration).

The suite has two complementary styles:

| Style | Base class | What it's for |
|---|---|---|
| **Unit** | `SimpleTestCase` + `MagicMock` | Pure logic — formatters, BibTeX generation, single-method behavior. No DB; runs in milliseconds. |
| **Integration** | `DatabaseTestCase` (subclass of Django's `TestCase`, in `website/tests/base.py`) | View, queryset, template, and URL-routing regressions. Each test runs inside a transaction that is rolled back, so tests stay isolated. |

The `DatabaseTestCase` base provides `make_person`, `make_publication`, `make_talk`, and `make_news_item` helpers — use those rather than hand-rolling fixtures. They're thin wrappers over the `factory_boy` factories in `website/tests/factories.py`, which are the single source of truth for building model instances; reach for a factory directly when you need an entity the helpers don't cover or want to customize fields.

### When to add a test

When you fix a bug that's reachable through a real queryset, URL, view, or template, add a regression test **before** applying the fix. The point is to pin behavior so the bug can't quietly re-emerge later. The existing tests show the pattern:

- `NewsItemNullAuthorViewTests` — view-level regression for a null-FK that crashed `/news/<id>/`
- `PublicationsViewQueryCountTests` — query-count regression that pins the `prefetch_related` batch on `/publications/`
- `BibtexCitationTests` / `FormattedForumNameTests` — pure-logic regressions for publication-formatting bugs

If a fix is genuinely not unit-testable (FD leaks, `super().save()`-dependent paths), say so explicitly in the commit body rather than writing a brittle test or skipping silently.

### Database migrations (#1317)

`website/migrations/` is committed. When you change a model:

```bash
# inside the website container
python manage.py makemigrations website   # review the new file, then commit it with the model change
python manage.py migrate
```

CI fails a change whose models differ from the migrations (`makemigrations --check`),
and rehearses every migration against both servers' schemas. The servers never run
`makemigrations`; the deploy workflows apply committed migrations as a step of their
own (`manage.py migrate_safely`, see `docs/DEPLOYMENT.md`). The local-dev stack
migrates on start (`ML_MIGRATE_ON_START=true` in `docker-compose-local-dev.yml`).

A migration must leave a schema the previous release's code still works on, because
a revert does not undo it. Don't reuse a name from the frozen server fixtures
(`website/tests/test_migration_names.py` checks).

**Laptops with the old, gitignored history:** before you pull the commit that adds
`website/migrations/`, delete your own generated migration files. They were
ignored, so git overwrites your `0001_initial.py` without asking and leaves your
`0002_...` files behind, now untracked and stacked on the committed `0001_initial`
that already contains their changes: `git add .` would commit them, and the first
committed `0002` would give Django two conflicting histories:

```bash
git status --short --ignored website/migrations/   # these are yours, not the repo's
rm -f website/migrations/0*.py
git pull
```

If you already pulled, delete only the untracked files (this keeps the committed
baseline):

```bash
git clean -n website/migrations/   # dry run: lists what would go
git clean -f website/migrations/
```

Your local database already records `website.0001_initial`, so the committed one is
treated as applied. If `migrate` then complains about columns that already exist, or
you restored a dump with tables but no `website` rows in `django_migrations`, run
`python manage.py migrate website 0001 --fake` once. Never use `--fake-initial`.

### Troubleshooting tests

The test database is built by running the committed migrations, like a server
(the old `MIGRATION_MODULES` shim in `settings_test.py` is gone). If a run fails at
test-DB creation with **`database "test_makeability" already exists`**, a prior run
left it behind; answer `yes`, pass `--noinput`, or drop it:

```bash
docker exec makeabilitylabwebsite-db-1 psql -U admin -d postgres -c "DROP DATABASE IF EXISTS test_makeability;"
```

### Continuous integration

`.github/workflows/test.yml` runs the suite (with `settings_test`, against a Postgres 16 service container) on every push to `master` and every pull request. GitHub Actions is free and unlimited for this public repo. A failing run shows a red ✗ on the commit/PR and emails the author — it **reports** status, it does not block the push or the test-server deploy. Each run also measures coverage (see [Test coverage](#test-coverage)). The remaining testing roadmap (Pa11y-in-CI, test backfill) is tracked in [#1278](https://github.com/makeabilitylab/makeabilitylabwebsite/issues/1278).

### Test coverage

The CI `test` job wraps the suite in [`coverage`](https://coverage.readthedocs.io/) and posts a per-file table to the run's **Summary** tab. Coverage is **report-only** — there is no `--fail-under` gate, so a low number never fails CI; it's a signal for deciding what to backfill next (#1278 item 5). Configuration is in `.coveragerc`: it measures the `website` app with branch coverage on, and leaves the vendored forks (`image_cropping/`, `sortedm2m_filter_horizontal_widget/`) and third-party packages out of scope.

To see coverage locally, inside the container:

```bash
# coverage lives in requirements-dev.txt (test-only, not in the prod image)
pip install -r requirements-dev.txt
coverage run manage.py test website --settings=makeabilitylab.settings_test
coverage report   # text table with the uncovered line numbers
coverage html     # browsable htmlcov/index.html
```

## Accessibility Testing

We use [Pa11y CI](https://github.com/pa11y/pa11y-ci) with the [Axe](https://www.deque.com/axe/) engine to run automated accessibility checks against the local site. Tests are configured in `.pa11yci.json` and target WCAG 2.0 AA compliance.

### Running Accessibility Checks

Make sure the website is running first, then run the a11y service:
```bash
# Start the website (if not already running)
docker-compose -f docker-compose-local-dev.yml up -d

# Run accessibility checks
docker-compose -f docker-compose-local-dev.yml --profile testing run --rm a11y
```

To generate a JSON report:
```bash
docker-compose -f docker-compose-local-dev.yml --profile testing run --rm a11y sh -c "
  npm install -g pa11y-ci &&
  pa11y-ci --config /workspace/.pa11yci.json --json | tee /workspace/a11y-report.json
"
```

### Configuring Tests

Edit `.pa11yci.json` to add or remove URLs to test. The `urls` array lists every page that will be checked.

## Pull Request Guidelines

- **UI changes require mockups**: Include before/after screenshots or design mockups so we can collectively agree on the visual direction. See [issue #287](https://github.com/makeabilitylab/makeabilitylabwebsite/issues/287) for a good example.

- **One issue per branch**: Keep PRs focused on a single issue for easier review.

- **Run the test suite**: `docker exec makeabilitylabwebsite-website-1 python manage.py test website --settings=makeabilitylab.settings_test` should pass before opening a PR (CI runs the same command). If your fix is reachable through a real queryset, view, or template, add a regression test (see [Running the Test Suite](#running-the-test-suite)).

- **Test locally**: Verify your changes work in the browser before submitting.

- **Run accessibility checks**: Run the a11y service before submitting UI changes to catch WCAG violations early.

- **Clear descriptions**: Explain what changed and why in your PR description.

## Troubleshooting

See our [Troubleshooting Wiki](https://github.com/makeabilitylab/makeabilitylabwebsite/wiki/Troubleshooting) for common issues and solutions.