# All Dockerfiles must start with a 'FROM' instruction, which specifies a base image
# See: https://docs.docker.com/engine/reference/builder/#format
#
# Note, some online sources say that you should put FROM django here (e.g., https://runnable.com/docker/python/dockerize-your-django-application)
# but, in fact, you should NOT do this according to the official docs (as this approach has been deprecated). 
# See: https://hub.docker.com/_/django/
# 
# So, instead, we start from an official Docker-created base image of Python.
#
# Keep the tag current (#1460): Dependabot proposes new 3.13.x patch tags, and the
# weekly Security audit workflow scans this image with Trivy. Pin the Debian
# release in the tag (-bookworm) so a new Debian release (and its ImageMagick 7)
# arrives only as a deliberate change, not on a routine rebuild. In Dec 2026 the
# old python:3.13.1 tag (Debian 12.9, Jan 2025) carried 41 critical and 1,373
# high fixed vulnerabilities; 3.13.18-bookworm (Debian 12.15) carried 17.
FROM python:3.13.18-bookworm

RUN echo "Building the Makeability Lab Docker image..."

# The ENV instruction sets environment variables.
# See: https://docs.docker.com/engine/reference/builder/#environment-replacement
#
# PYTHONUNBUFFERED=1: Ensures stdout/stderr streams are unbuffered for real-time logging
# PYTHONDONTWRITEBYTECODE=1: Prevents Python from writing .pyc bytecode files to 
#                            __pycache__ directories, keeping the container cleaner.
ENV PYTHONUNBUFFERED=1
ENV PYTHONDONTWRITEBYTECODE=1

# Upgrade pip to avoid version warnings during package installation, and the
# base image's bundled setuptools, which lags its security fixes.
RUN pip install --upgrade pip setuptools

# Install system dependencies required by the application:
# - imagemagick: Image processing for thumbnails and conversions
# - ghostscript: PDF processing (required by imagemagick for PDFs)
# - sqlite3: Useful for debugging, though we use PostgreSQL in production
# - git: lets docker-entrypoint.sh read the commit SHA from a mounted
#        checkout in local dev (#1366); server images get it from the
#        ML_GIT_SHA build argument instead (#1533)
# - ffmpeg: converts uploaded banner videos to a web-ready MP4 of at most
#           10 MB (#1468). The package also provides ffprobe. It grows
#           this layer by about 560 MB (132 MB -> 692 MB): apt counts 361 MB
#           for ffmpeg's packages, plus the packages it upgrades, which are
#           stored again in this layer.
#
# `apt-get upgrade` first: the python base image is rebuilt only every few weeks,
# so it lags Debian's security updates (zlib, PAM, librsvg, ... in Dec 2026).
# This picks them up whenever this layer rebuilds, i.e. on any change above it,
# including a new base image pulled by `docker compose build --pull` on deploy.
#
# We clean up the apt cache afterward to reduce the final image size.
RUN apt-get update \
    && apt-get --assume-yes upgrade \
    && apt-get --assume-yes install --no-install-recommends \
        imagemagick \
        ghostscript \
        sqlite3 \
        git \
        ffmpeg \
    && apt-get clean \
    && rm -rf /var/lib/apt/lists/*

# Create a system user for running the application.
# We use 'apache' with UID/GID 48 to match the user mapping on the UW production
# servers. The name is arbitrary but 'apache' is convenient for this purpose.
RUN useradd -u 48 apache && groupmod -g 48 apache

# The WORKDIR instruction sets the working directory for subsequent instructions.
# If the directory doesn't exist, it will be created automatically.
# See: https://docs.docker.com/engine/reference/builder/#workdir
WORKDIR /code

# Copy and install Python dependencies first, before copying the rest of the code.
# This leverages Docker's layer caching: if requirements.txt hasn't changed,
# Docker reuses the cached layer and skips the slow pip install step.
#
# The -r flag tells pip to install all packages listed in the requirements file.
# The --no-cache-dir flag prevents pip from caching downloaded packages,
# reducing the final image size.
# See: https://docs.docker.com/engine/reference/builder/#run
COPY requirements.txt /code/
RUN pip3 install --no-cache-dir -r requirements.txt

# Copy the application code into the container.
# This is done after pip install so code changes don't invalidate the
# dependency cache layer.
COPY . /code/

# Collect the CSS, JS and images into /staticfiles, which WhiteNoise serves at
# /assets/ (#1528; see STATIC_ROOT in settings.py). Doing it here means every
# image carries the static files that match its code, and a stylesheet that
# references a missing file fails the build instead of shipping.
#
# /staticfiles is outside /code because local dev mounts the checkout over
# /code. It stays owned by root: the app only reads it.
RUN python manage.py collectstatic --noinput \
    && chmod -R a+rX /staticfiles

# Copy custom ImageMagick policy to allow PDF processing.
# See: https://github.com/makeabilitylab/makeabilitylabwebsite/issues/974
COPY imagemagick-policy.xml /etc/ImageMagick-6/policy.xml

# /code stays owned by root, so the app can read its code but never change it
# (#1533). The servers run this copy, not a mounted checkout, and the container
# user reads it through the "other" permission bits it had in the checkout; the
# deploy preflight fails before the swap if any file or folder isn't readable.
# Everything the app writes goes to media/ (a mount) or the temp dir. There is
# no `chmod -R` here on purpose: it would store a second copy of every file in
# a new layer, as the old `chown -R apache /code` did.
#
# Local dev mounts the checkout over /code, so its permissions are the host's.

# Switch to non-root user for security.
# All subsequent commands (and the running container) will use this user.
USER apache

# The commit this image was built from, reported as git_sha by /version.json
# (#1459, #1533). The deploy workflows pass it as a build argument (see
# docker-compose.yml); .git is not copied into the image, so this is the only
# place a server container learns its commit. Last, so a new SHA rebuilds
# nothing but these two cheap layers. Empty when built without the argument
# (local dev), and the entrypoint then falls back to `git rev-parse`.
ARG ML_GIT_SHA=""
ENV ML_GIT_SHA="${ML_GIT_SHA}"

# Start the application via the entrypoint script, which runs the startup
# maintenance commands and starts the server.
CMD ["/code/docker-entrypoint.sh"]
