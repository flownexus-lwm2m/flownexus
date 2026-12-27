# Django image with customer apps, one directory per app in the build context.
# The installed packages of the base image are constraints, so an app cannot
# change core dependencies. Used by the stack role and by make server-run.

ARG FLOWNEXUS_DJANGO_IMAGE

FROM ghcr.io/astral-sh/uv:0.13.14@sha256:c27ad011934a5ce853963fef628d402706dac38f6621bf9ccdae416e8fb225e8 AS uv

FROM ${FLOWNEXUS_DJANGO_IMAGE}

USER root

COPY . /opt/flownexus-apps/

RUN --mount=type=bind,from=uv,source=/uv,target=/bin/uv \
    uv pip freeze --python /django/.venv/bin/python --exclude-editable > /tmp/constraints.txt \
    && uv pip install --no-cache --python /django/.venv/bin/python --constraint /tmp/constraints.txt \
       /opt/flownexus-apps/*/ \
    && rm /tmp/constraints.txt \
    && python manage.py collectstatic --noinput \
    && chmod -R a+rX /opt/flownexus-apps /django/.venv /django/static_collect

USER django
