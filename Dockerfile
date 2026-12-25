FROM python:3.15.3-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a AS python-base

FROM python-base AS node
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl xz-utils \
    && rm -rf /var/lib/apt/lists/*
# Official Node and npm archives, with their verified upstream checksums.
RUN curl --fail --location --retry 3 --output /tmp/node.tar.xz https://nodejs.org/dist/v26.15.1/node-v26.15.1-linux-x64.tar.xz \
    && echo '382e7f8a496c242fcfa2063d23d7904cb5b0629a6cb059e26548f047511e41ae  /tmp/node.tar.xz' | sha256sum --check - \
    && mkdir /opt/node \
    && tar -xJf /tmp/node.tar.xz -C /opt/node --strip-components=1 \
    && rm /tmp/node.tar.xz
RUN curl --fail --location --retry 3 --output /tmp/npm.tgz https://registry.npmjs.org/npm/-/npm-12.2.3.tgz \
    && echo 'a2f98d4517bbe89bdca7513a88e78f43a1fd66be1730eaea81f69e18d86d46f3f75d29762e8fdaf42d4de7f8d194b2ebb2a09e9bfa268067591e96796baca7d5  /tmp/npm.tgz' | sha512sum --check - \
    && rm -rf /opt/node/lib/node_modules/npm \
    && mkdir /opt/node/lib/node_modules/npm \
    && tar -xzf /tmp/npm.tgz -C /opt/node/lib/node_modules/npm --strip-components=1 \
    && rm /tmp/npm.tgz

FROM python-base AS runtime-base
# Chrome's shared libraries and SSH are runtime requirements. Application fonts
# are copied with their notices; system fonts cover fallback characters.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates openssh-client fonts-liberation fonts-noto-color-emoji \
       libasound2t64 libatk-bridge2.0-0t64 libatk1.0-0t64 libatspi2.0-0t64 \
       libatomic1 libcairo2 libcups2t64 libdbus-1-3 libdrm2 libgbm1 libglib2.0-0t64 \
       libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 libxcomposite1 \
       libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=node /opt/node /opt/node
ENV PATH="/opt/venv/bin:/opt/node/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 \
    HOME=/home/publisher \
    XDG_CONFIG_HOME=/tmp/chromium-config XDG_CACHE_HOME=/tmp/chromium-cache

FROM runtime-base AS build
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN UV_PYTHON_DOWNLOADS=never uv sync --locked --extra dev --no-install-project --python /usr/local/bin/python
COPY tools/ghost-theme/package.json tools/ghost-theme/package-lock.json tools/ghost-theme/install_browser.py tools/ghost-theme/browser-version.json ./tools/ghost-theme/
RUN npm --prefix tools/ghost-theme ci --omit=dev --ignore-scripts --no-audit --no-fund \
    && python tools/ghost-theme/install_browser.py
COPY . .
RUN uv build --wheel --no-build-isolation --out-dir /tmp/wheels \
    && uv export --quiet --locked --no-dev --no-emit-project --format requirements-txt --output-file /tmp/runtime-requirements.txt \
    && python -m venv /opt/venv \
    && uv pip sync --python /opt/venv/bin/python --require-hashes /tmp/runtime-requirements.txt \
    && uv pip install --python /opt/venv/bin/python --no-deps /tmp/wheels/*.whl \
    && uv pip check --python /opt/venv/bin/python \
    && rm -rf /app/.venv \
    && chmod -R a+rX,go-w /app /opt/venv \
    && python deploy/container/build_metadata.py

FROM runtime-base AS publisher
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY --from=build /app /app
COPY --from=build /usr/local/share/wtf-adsb-publisher /usr/local/share/wtf-adsb-publisher
RUN groupadd --gid 1000 publisher \
    && useradd --uid 1000 --gid publisher --create-home --home-dir /home/publisher --shell /bin/sh publisher \
    && install -d -o publisher -g publisher -m 0700 /home/publisher/.ssh /app/artifacts/ghost-theme
USER publisher:publisher
ENTRYPOINT ["python", "/app/deploy/container/entrypoint.py"]
CMD ["--help"]
