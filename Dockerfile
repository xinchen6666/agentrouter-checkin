ARG PYTHON_IMAGE=python:3.12-slim
FROM ${PYTHON_IMAGE} AS builder
ARG DEBIAN_MIRROR=https://deb.debian.org

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
RUN python -c "from pathlib import Path; import os; p = Path('/etc/apt/sources.list.d/debian.sources'); p.write_text(p.read_text().replace('http://deb.debian.org', os.environ['DEBIAN_MIRROR'])); Path('/etc/apt/apt.conf.d/80checkin-timeouts').write_text('Acquire::Retries \"2\"; Acquire::http::Timeout \"30\"; Acquire::https::Timeout \"30\";')" \
    && apt-get update \
    && apt-get install -y --no-install-recommends build-essential pkg-config libffi-dev libssl-dev ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /build
COPY pyproject.toml README.md LICENSE THIRD_PARTY_NOTICES.md requirements.lock requirements-build.lock ./
COPY checkin_app/ ./checkin_app/
ARG PIP_INDEX_URL=https://pypi.org/simple
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --require-hashes --only-binary=:all: -r requirements.lock \
    && python -m pip install --require-hashes --only-binary=:all: -r requirements-build.lock \
    && python -m build --no-isolation --wheel \
    && /opt/venv/bin/pip install --no-deps dist/*.whl

FROM ${PYTHON_IMAGE} AS runtime
ARG DEBIAN_MIRROR=https://deb.debian.org
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_URL=sqlite:////app/data/checkin.db \
    SECRET_KEY_PATH=/app/.secrets/credential.key \
    INSTANCE_LOCK_PATH=/app/data/.web.lock
RUN python -c "from pathlib import Path; import os; p = Path('/etc/apt/sources.list.d/debian.sources'); p.write_text(p.read_text().replace('http://deb.debian.org', os.environ['DEBIAN_MIRROR'])); Path('/etc/apt/apt.conf.d/80checkin-timeouts').write_text('Acquire::Retries \"2\"; Acquire::http::Timeout \"30\"; Acquire::https::Timeout \"30\";')" \
    && apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates tzdata libstdc++6 nodejs libseccomp2 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 checkin \
    && useradd --uid 10001 --gid 10001 --create-home checkin \
    && install -d -o checkin -g checkin -m 0700 /app/data /app/.secrets
COPY --from=builder /opt/venv /opt/venv
COPY deploy/backup.py /usr/local/bin/checkin-backup
COPY scripts/verify_links.py /app/scripts/verify_links.py
RUN chmod 0644 /usr/local/bin/checkin-backup /app/scripts/verify_links.py
WORKDIR /app
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).read()"
CMD ["uvicorn", "checkin_app.web.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "127.0.0.1", "--no-access-log"]
