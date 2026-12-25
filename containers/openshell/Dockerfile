# Security fixes awaiting stable CPython releases; no interpreter ABI changes.
FROM --platform=$BUILDPLATFORM python:3.14-slim-bookworm@sha256:3fe1a0b6c2d6b2ebb572906cdabeca75aeb558c0c17db5ffefbcf8094871c32b AS python-security
COPY containers/python-security/ /security/
RUN apt-get update && apt-get install -y --no-install-recommends patch \
    && python /security/build.py /patched-stdlib

FROM ghcr.io/astral-sh/uv:0.13.8@sha256:5cc1805e2426484abca4ad46ea783bab281fdb225fd82d8ce6d66a81254bac85 AS uv

# The sandbox base ships gh v2.102.0, built with Go 1.27.1 and golang.org/x/net
# v0.58.0 (GO-2026-6603/6604/6611/6612). gh v2.104.0 requires x/net v0.60.0 or later,
# klauspost/compress v1.20.4 (GO-2026-6865, fixed in v1.20.2) and
# go.opentelemetry.io/otel v1.47.0 (GHSA-q7gw-24fr-5p69), so no module override
# is needed. Replace the base's gh with v2.104.0 built from the checksum-verified
# source with Go 1.27.4, which satisfies its `toolchain go1.27.4` (GO-2026-6859).
FROM --platform=$BUILDPLATFORM golang:1.27.4-alpine3.23@sha256:146e3b9c7c1e2ec3d3f5348c8a686151a75e1976e50efac9fc022ebe446a9a82 AS gh-build
ARG TARGETARCH
WORKDIR /src
RUN wget -q https://github.com/cli/cli/archive/refs/tags/v2.104.0.tar.gz -O /tmp/gh.tar.gz \
    && echo "779060cbdc5a354fa2fc8afb56e9277f64a29ac599daefd941558356509081e4  /tmp/gh.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/gh.tar.gz --strip-components=1 \
    && CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH go build -trimpath \
        -ldflags '-s -w -X github.com/cli/cli/v2/internal/build.Version=2.104.0-niuu.1 -X github.com/cli/cli/v2/internal/build.Date=2026-11-12' \
        -o /out/gh ./cmd/gh

FROM ghcr.io/nvidia/openshell-community/sandboxes/base@sha256:aeef1c63f00e2913ea002ccb3aaf925f338b5c5d70e63576f0d95c16a138044e AS base

USER root
WORKDIR /app

COPY --from=uv /uv /uvx /usr/local/bin/
# CI passes the UTC date, so the registry layer cache cannot keep this upgrade
# (and the security fixes it pulls) for more than a day.
ARG OS_PACKAGES_REFRESH=
# Refresh inherited runtime packages and the Python managed by uv.
RUN apt-get update && apt-get upgrade -y \
    && rm -rf /var/lib/apt/lists/* \
    && UV_PYTHON_INSTALL_DIR=/sandbox/.uv/python uv python install 3.14.10 \
    && PYTHON_BIN=$(UV_PYTHON_INSTALL_DIR=/sandbox/.uv/python uv python find 3.14.10) \
    && ln -sf "$PYTHON_BIN" /usr/local/bin/python \
    && ln -sf "$PYTHON_BIN" /usr/local/bin/python3 \
    && ln -sf "$PYTHON_BIN" /sandbox/.venv/bin/python \
    && sed -i 's/3.14.3/3.14.10/g' /sandbox/.venv/pyvenv.cfg \
    && UV_PYTHON_INSTALL_DIR=/sandbox/.uv/python uv python uninstall 3.14.3 \
    && uv pip install --python /sandbox/.venv/bin/python pip==26.2.2

RUN --mount=type=bind,from=python-security,source=/patched-stdlib,target=/patched-stdlib \
    --mount=type=bind,source=containers/python-security,target=/security \
    python /security/install.py /patched-stdlib && python /security/verify.py

COPY containers/node/npm-bootstrap/package.json containers/node/npm-bootstrap/package-lock.json containers/node/npm-bootstrap/replace-nested.sh /opt/npm-bootstrap/
RUN cd /opt/npm-bootstrap && GROK_HOME=/tmp/grok-install npm ci --omit=dev --libc=glibc --cache /tmp/npm-cache \
    && rm -rf /tmp/npm-cache /tmp/grok-install \
    && sh /opt/npm-bootstrap/replace-nested.sh /opt/npm-bootstrap node_modules/npm/node_modules glob minimatch path-scurry postcss-selector-parser +@isaacs/nonrecursive-glob-match \
    && rm -rf /usr/lib/node_modules/npm \
    && ln -s /opt/npm-bootstrap/node_modules/npm /usr/lib/node_modules/npm \
    && ln -sf /usr/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

COPY containers/openshell/npm-tools/package.json containers/openshell/npm-tools/package-lock.json /opt/openshell-tools/
RUN cd /opt/openshell-tools && GROK_HOME=/tmp/grok-install npm ci --omit=dev --libc=glibc --cache /tmp/npm-cache \
    && rm -rf /tmp/npm-cache /tmp/grok-install \
    && rm -rf /usr/lib/node_modules/@github /usr/lib/node_modules/@hono /usr/lib/node_modules/tar \
    && ln -s /opt/openshell-tools/node_modules/@github /usr/lib/node_modules/@github \
    && ln -s /opt/openshell-tools/node_modules/@hono /usr/lib/node_modules/@hono \
    && ln -s /opt/openshell-tools/node_modules/tar /usr/lib/node_modules/tar \
    && ln -sf /opt/openshell-tools/node_modules/.bin/copilot /usr/local/bin/copilot

# Replace the base's gh before the filesystem is exported, so its layer is not kept.
COPY --from=gh-build /out/gh /usr/bin/gh
RUN gh --version

# Remove superseded upstream agents and installation caches before exporting
# the base filesystem. Deleting them in the final image would retain their layers.
RUN rm -rf /usr/lib/node_modules/opencode-ai /usr/lib/node_modules/@openai \
        /root/.local/share/claude /root/.local/bin/claude \
        /root/.npm /root/.cache /var/cache/apt/archives/* \
    && rm -f /usr/local/bin/claude /usr/local/bin/codex /usr/local/bin/opencode \
        /usr/bin/codex /usr/bin/opencode

FROM scratch
COPY --from=base / /
# COPY preserves the filesystem, but not the upstream image configuration.
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_PYTHON_INSTALL_DIR=/sandbox/.uv/python \
    PATH=/sandbox/.venv/bin:/usr/local/bin:/usr/bin:/bin \
    VIRTUAL_ENV=/sandbox/.venv
USER root
WORKDIR /app
ENTRYPOINT ["/bin/bash"]

# OpenShell's base image includes agent CLIs, but their versions are outside
# Niuu's release lifecycle. Install the same locked tools used by Skuld.
COPY containers/skuld/npm-tools/package.json containers/skuld/npm-tools/package-lock.json /opt/skuld-tools/
RUN cd /opt/skuld-tools \
    && GROK_HOME=/tmp/grok-install npm ci --omit=dev --libc=glibc --cache /tmp/npm-cache \
    && rm -rf /tmp/npm-cache /tmp/grok-install \
    && rm -rf /usr/lib/node_modules/@openai \
    && mkdir -p /usr/lib/node_modules \
    && mv /opt/skuld-tools/node_modules/@openai /usr/lib/node_modules/@openai \
    && ln -s /usr/lib/node_modules/@openai /opt/skuld-tools/node_modules/@openai \
    && ln -sf /opt/skuld-tools/node_modules/.bin/claude /usr/local/bin/claude \
    && ln -sf /usr/lib/node_modules/@openai/codex/bin/codex.js /usr/local/bin/codex \
    && ln -sf /opt/skuld-tools/node_modules/.bin/opencode /usr/local/bin/opencode \
    && ln -sf /opt/skuld-tools/node_modules/.bin/grok /usr/local/bin/grok \
    && ln -sf /opt/skuld-tools/node_modules/.bin/pi /usr/local/bin/pi

ARG TARGETARCH
COPY containers/skuld/install-muse.sh /tmp/install-muse.sh
RUN sh /tmp/install-muse.sh "$TARGETARCH" && rm /tmp/install-muse.sh

ENV UV_PROJECT_ENVIRONMENT=/opt/niuu
COPY pyproject.toml uv.lock README.md /app/
# Build the pinned OpenShell SDK from local source, without release downloads.
COPY vendor/openshell/ /app/vendor/openshell/
# Dependencies resolve from the lockfile alone, so this layer survives source
# edits; only the project itself is installed after src/ is copied.
RUN uv sync --frozen --no-dev --no-editable --no-cache --no-install-project --extra nats --extra dsh --extra mesh-k8s --extra otel
COPY src/ /app/src/
# migrations/ is force-included into the wheel as cli/migrations (see
# pyproject.toml); the build fails without it.
COPY migrations/ /app/migrations/
# The Ledger API contract: the wheel force-includes it into niuu.ledger_api.
COPY contracts/ledger-api/ /app/contracts/ledger-api/
# vendor/envoy_authz_protos/ is one of the wheel's registered package roots
# (see pyproject.toml); the build fails without it even though this image
# does not run identity.authz_main.
COPY vendor/ /app/vendor/
COPY scripts/openshell-run-installed-skuld.sh /usr/local/bin/openshell-run-installed-skuld
RUN uv sync --frozen --no-dev --no-editable --no-cache --extra nats --extra dsh --extra mesh-k8s --extra otel \
    && mkdir -p /run/secrets \
    && chmod 0755 /usr/local/bin/openshell-run-installed-skuld \
    && chown -R sandbox:sandbox /opt/niuu /run/secrets

ENV VIRTUAL_ENV=/opt/niuu
ENV PATH="/opt/niuu/bin:$PATH"

RUN apt-get update && apt-get install -y --no-install-recommends file \
    && rm -rf /var/lib/apt/lists/*

# Fail the image build if an advertised CLI is missing or cannot execute.
RUN test ! -e /usr/lib/node_modules/opencode-ai \
    && test ! -e /root/.local/share/claude \
    && test ! -e /root/.npm \
    && claude --version && codex --version && opencode --version && grok --version && pi --version && muse --version

USER sandbox
WORKDIR /sandbox
