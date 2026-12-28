# syntax=docker/dockerfile:1

FROM apache/airflow:3.1.8-python3.12

USER root

# Pin uv for reproducible isolated Python 3.14 backend builds
COPY --from=ghcr.io/astral-sh/uv:0.12.7 /uv /uvx /usr/local/bin/

ENV UV_PYTHON_INSTALL_DIR=/opt/cip-python \
    UV_LINK_MODE=copy

# Install pinned backend Python patch version and dependencies at image build time
RUN uv python install 3.14.3

WORKDIR /opt/cip-backend
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-cache --no-dev --python 3.14.3

COPY backend/app/ ./app/

RUN mkdir -p /opt/airflow/config /opt/airflow/logs /opt/airflow/fastembed_cache && \
    chown -R 50000:0 /opt/cip-backend /opt/cip-python /opt/airflow/config /opt/airflow/logs /opt/airflow/fastembed_cache && \
    chmod -R a+rX /opt/cip-backend /opt/cip-python

WORKDIR /opt/airflow
USER airflow
