FROM ghcr.io/astral-sh/uv:0.11.6 AS uv
FROM python:3.12-slim-bookworm

ARG CLOUD_GUARD_UID=10001
ARG CLOUD_GUARD_GID=10001
ARG UV_DEFAULT_INDEX=https://mirrors.aliyun.com/pypi/simple/
ARG UV_HTTP_TIMEOUT=120

ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    CLOUD_GUARD_CONFIG=/etc/cloud-guard/config.yaml \
    CREDENTIALS_DIRECTORY=/run/secrets

COPY --from=uv /uv /uvx /usr/local/bin/

RUN groupadd --gid "${CLOUD_GUARD_GID}" cloud-guard-clients \
    && useradd \
        --uid "${CLOUD_GUARD_UID}" \
        --gid cloud-guard-clients \
        --home-dir /nonexistent \
        --no-create-home \
        --shell /usr/sbin/nologin \
        cloud-guard \
    && install -d \
        -o cloud-guard \
        -g cloud-guard-clients \
        -m 0700 \
        /var/lib/cloud-guard \
        /var/lib/cloud-guard/backups \
    && install -d \
        -o cloud-guard \
        -g cloud-guard-clients \
        -m 0770 \
        /run/cloud-guard

WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --extra aliyun --no-install-project

COPY src/ src/
RUN uv sync --frozen --no-dev --extra aliyun

USER cloud-guard

VOLUME ["/var/lib/cloud-guard", "/run/cloud-guard"]

CMD ["sh", "-c", "umask 0007 && exec cloud-guard serve"]
