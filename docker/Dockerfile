# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:latest AS uv

FROM python:3.12-slim AS core

ENV GLOVEBOX_IN_SANDBOX=1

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
ARG DBT_CORE_VERSION=""
ARG DBT_DUCKDB_VERSION=""
ARG SQLFLUFF_VERSION=""
ARG SQLFMT_VERSION=""
# Prepare project dependencies host-side (`dbt deps` / `uv sync`) before container launch so runtime stays strictly `--network none`.
RUN uv pip install --system --no-cache \
    "dbt-core${DBT_CORE_VERSION:+==${DBT_CORE_VERSION}}" \
    "dbt-duckdb${DBT_DUCKDB_VERSION:+==${DBT_DUCKDB_VERSION}}" \
    "sqlfluff${SQLFLUFF_VERSION:+==${SQLFLUFF_VERSION}}"
# Keep sqlfmt isolated from dbt-core so their pathspec requirements cannot conflict.
RUN UV_TOOL_DIR=/opt/uv-tools UV_TOOL_BIN_DIR=/usr/local/bin \
    uv tool install "shandy-sqlfmt[jinjafmt]${SQLFMT_VERSION:+==${SQLFMT_VERSION}}" \
    && chmod -R a+rX /opt/uv-tools
USER glovebox

FROM dbt AS dbt-bigquery

USER root
ARG DBT_BIGQUERY_VERSION=""
RUN uv pip install --system --no-cache "dbt-bigquery${DBT_BIGQUERY_VERSION:+==${DBT_BIGQUERY_VERSION}}"
USER glovebox

FROM dbt AS dbt-snowflake

USER root
ARG DBT_SNOWFLAKE_VERSION=""
RUN uv pip install --system --no-cache "dbt-snowflake${DBT_SNOWFLAKE_VERSION:+==${DBT_SNOWFLAKE_VERSION}}"
USER glovebox

FROM dbt AS dbt-databricks

USER root
ARG DBT_DATABRICKS_VERSION=""
RUN uv pip install --system --no-cache "dbt-databricks${DBT_DATABRICKS_VERSION:+==${DBT_DATABRICKS_VERSION}}"
USER glovebox

FROM dbt AS dbt-postgres

USER root
ARG DBT_POSTGRES_VERSION=""
RUN uv pip install --system --no-cache "dbt-postgres${DBT_POSTGRES_VERSION:+==${DBT_POSTGRES_VERSION}}"
USER glovebox

FROM core AS sqlmesh

USER root
ARG SQLMESH_VERSION=""
ARG SQLFLUFF_VERSION=""
RUN uv pip install --system --no-cache \
    "sqlmesh${SQLMESH_VERSION:+==${SQLMESH_VERSION}}" \
    "sqlfluff${SQLFLUFF_VERSION:+==${SQLFLUFF_VERSION}}"
USER glovebox

FROM sqlmesh AS sqlmesh-bigquery

USER root
ARG SQLMESH_VERSION=""
RUN uv pip install --system --no-cache "sqlmesh[bigquery]${SQLMESH_VERSION:+==${SQLMESH_VERSION}}"
USER glovebox

FROM sqlmesh AS sqlmesh-snowflake

USER root
ARG SQLMESH_VERSION=""
RUN uv pip install --system --no-cache "sqlmesh[snowflake]${SQLMESH_VERSION:+==${SQLMESH_VERSION}}"
USER glovebox

FROM sqlmesh AS sqlmesh-databricks

USER root
ARG SQLMESH_VERSION=""
RUN uv pip install --system --no-cache "sqlmesh[databricks]${SQLMESH_VERSION:+==${SQLMESH_VERSION}}"
USER glovebox

FROM sqlmesh AS sqlmesh-postgres

USER root
ARG SQLMESH_VERSION=""
RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 libpq-dev gcc libc6-dev \
    && uv pip install --system --no-cache "sqlmesh[postgres]${SQLMESH_VERSION:+==${SQLMESH_VERSION}}" \
    && apt-get purge -y libpq-dev gcc libc6-dev \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*
USER glovebox

FROM core AS dbt-fusion

USER root
ARG DBT_FUSION_VERSION=""
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && curl -fsSL https://public.cdn.getdbt.com/fs/install/install.sh -o /tmp/dbt-fusion-install.sh \
    && mkdir -p /tmp/dbt-fusion-home \
    && touch /tmp/dbt-fusion-home/.bashrc \
    && if [ -n "${DBT_FUSION_VERSION}" ]; then \
         HOME=/tmp/dbt-fusion-home sh /tmp/dbt-fusion-install.sh --prefix /usr/local --version "${DBT_FUSION_VERSION}"; \
       else \
         HOME=/tmp/dbt-fusion-home sh /tmp/dbt-fusion-install.sh --prefix /usr/local; \
       fi \
    && chmod 0755 /usr/local/bin/dbt \
    && rm -rf /tmp/dbt-fusion-home /tmp/dbt-fusion-install.sh \
    && apt-get purge -y curl \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*
USER glovebox
