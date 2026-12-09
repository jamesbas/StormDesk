# syntax=docker/dockerfile:1.7

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ---------- builder: resolve pinned deps + build the package into a venv ----------
FROM ${PYTHON_IMAGE} AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

WORKDIR /build
COPY pyproject.toml README.md ./
COPY src/stormdesk ./src/stormdesk
RUN pip install .

# ---------- runtime: slim image + Microsoft ODBC Driver 18 ----------
FROM ${PYTHON_IMAGE} AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/opt/venv/bin:${PATH}"

# https://learn.microsoft.com/sql/connect/odbc/linux-mac/installing-the-microsoft-odbc-driver-for-sql-server
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl gnupg; \
    curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
      | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg; \
    curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list \
      -o /etc/apt/sources.list.d/mssql-release.list; \
    apt-get update; \
    ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql18 unixodbc; \
    apt-get purge -y --auto-remove curl gnupg; \
    rm -rf /var/lib/apt/lists/*

COPY --from=builder /opt/venv /opt/venv

RUN useradd --create-home --uid 10001 stormdesk
USER stormdesk
WORKDIR /home/stormdesk
# Replay packs (SPEC §7: replay runs in Azure too); resolved relative to WORKDIR via REPLAY_FILE.
COPY --chown=stormdesk replay/*.json ./replay/
# DB bootstrap for the db-init job (SQL is private, so it runs inside the Container Apps VNet).
COPY --chown=stormdesk db ./db
COPY --chown=stormdesk infra/hooks/db_bootstrap.py ./infra/hooks/

EXPOSE 8000
CMD ["uvicorn", "stormdesk.web.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
