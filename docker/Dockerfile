# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:latest AS uv

FROM python:3.12-slim AS core

ARG OCI_IMAGE_SOURCE=""
LABEL org.opencontainers.image.title="Glovebox" \
      org.opencontainers.image.description="Open, composable sandbox runtime for data engineering workloads and coding agents" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.source="${OCI_IMAGE_SOURCE}"

COPY --from=uv /uv /usr/local/bin/uv

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates \
       git \
       jq \
       tini \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 glovebox \
    && useradd --uid 10001 --gid glovebox --shell /usr/sbin/nologin --create-home glovebox \
    && mkdir -p /workspace /fixtures /state /artifacts /etc/glovebox /opt/glovebox \
    && chown -R glovebox:glovebox /workspace /fixtures /state /artifacts

WORKDIR /opt/glovebox
COPY pyproject.toml README.md ./
COPY spec ./spec
COPY prompts ./prompts
COPY src ./src
RUN uv pip install --system --no-cache .

COPY docker/duckdb_init.sql /etc/glovebox/duckdb_init.sql
COPY docker/entrypoint.sh /usr/local/bin/glovebox-entrypoint
RUN chmod 0755 /usr/local/bin/glovebox-entrypoint \
    && chmod 0644 /etc/glovebox/duckdb_init.sql

USER glovebox
WORKDIR /workspace
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/glovebox-entrypoint"]
CMD []

FROM core AS dbt

USER root
RUN uv pip install --system --no-cache \
    dbt-core \
    dbt-duckdb \
    sqlfluff
USER glovebox

FROM dbt AS dbt-bigquery

USER root
RUN uv pip install --system --no-cache dbt-bigquery
USER glovebox

FROM dbt AS dbt-snowflake

USER root
RUN uv pip install --system --no-cache dbt-snowflake
USER glovebox

FROM dbt AS dbt-databricks

USER root
RUN uv pip install --system --no-cache dbt-databricks
USER glovebox

FROM dbt AS dbt-postgres

USER root
RUN uv pip install --system --no-cache dbt-postgres
USER glovebox
