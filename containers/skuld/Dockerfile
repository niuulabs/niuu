FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS builder

ARG TARGETARCH


# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install build dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    python3 \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# Install uv from a pinned release archive and resolve from the committed lockfile.
RUN set -eux; \
    UV_VERSION="0.13.7"; \
    case "${TARGETARCH}" in \
      amd64) UV_ARCHIVE="uv-x86_64-unknown-linux-gnu.tar.gz"; UV_SHA256="c5221ff41b7892bfc223543883600125f6a47fe845093e0f5bdff4f359196d83" ;; \
      arm64) UV_ARCHIVE="uv-aarch64-unknown-linux-gnu.tar.gz"; UV_SHA256="71279f8d3c67241e807b9d8db872d1bf541579fb9f08b7d1eb1682196d1e57dc" ;; \
      *) echo "Unsupported TARGETARCH: ${TARGETARCH}" >&2; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/${UV_ARCHIVE}" -o "/tmp/${UV_ARCHIVE}"; \
    echo "${UV_SHA256}  /tmp/${UV_ARCHIVE}" | sha256sum -c -; \
    tar -xzf "/tmp/${UV_ARCHIVE}" -C /tmp; \
    install -m 0755 "/tmp/${UV_ARCHIVE%.tar.gz}/uv" /usr/local/bin/uv; \
    rm -rf "/tmp/${UV_ARCHIVE}" "/tmp/${UV_ARCHIVE%.tar.gz}"

# Dependency venv only. It resolves from the lockfile alone, so it survives
# source edits; the runtime image copies it as one layer that session nodes
# keep cached until uv.lock changes.
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
COPY pyproject.toml uv.lock README.md /app/
# Build the pinned OpenShell SDK from local source, without release downloads.
COPY vendor/openshell/ /app/vendor/openshell/
# --extra dsh --extra mesh-k8s bundles the DeepSeek Harness runtime (single-file exe, exact-pinned)
# for DshJsonRpcTransport; the binary needs no Node at runtime.
# --extra nats: a session whose mesh transport is NATS (mesh.nats) cannot start
# without nats-py.
RUN uv sync --frozen --no-dev --no-editable --no-install-project --extra otel --extra dsh --extra mesh-k8s --extra nats

# ---------------------------------------------------------------------------
# Project wheel — the only part of the Python install a source edit changes
# ---------------------------------------------------------------------------
FROM builder AS project
COPY src/ /app/src/
# migrations/ is force-included into the wheel as cli/migrations (see
# pyproject.toml); the build fails without it.
COPY migrations/ /app/migrations/
# The Ledger API contract: the wheel force-includes it into niuu.ledger_api.
COPY contracts/ledger-api/ /app/contracts/ledger-api/
# vendor/envoy_authz_protos/ provides the envoy.service.auth.v3 ext_authz
# bindings identity/authz_main.py needs (see its README); vendored instead of
# depending on xds-protos, which bundled a copy of opentelemetry/proto/** that
# collided with the otel extra installed above.
COPY vendor/ /app/vendor/
RUN uv build --wheel --out-dir /dist

# ---------------------------------------------------------------------------
# gh v2.104.0 requires klauspost/compress v1.20.4 (GO-2026-6865, fixed in v1.20.2),
# go.opentelemetry.io/otel v1.47.0 (GHSA-q7gw-24fr-5p69) and golang.org/x/net
# v0.60.0 or later, so no module override is needed. Build it from the
# checksum-verified source with Go 1.27.4, which satisfies its `toolchain go1.27.4`
# (GO-2026-6859), to keep the version pinned and the toolchain current.
# ---------------------------------------------------------------------------
FROM --platform=$BUILDPLATFORM golang:1.27.4-alpine3.23@sha256:f70850ef6ce341e8b6427f677049145d63c0b7ce002d4d7e3d464828b1b96dcd AS gh-build
ARG TARGETARCH
WORKDIR /src
RUN wget -q https://github.com/cli/cli/archive/refs/tags/v2.104.0.tar.gz -O /tmp/gh.tar.gz \
    && echo "779060cbdc5a354fa2fc8afb56e9277f64a29ac599daefd941558356509081e4  /tmp/gh.tar.gz" | sha256sum -c - \
    && tar -xzf /tmp/gh.tar.gz --strip-components=1 \
    && CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH go build -trimpath \
        -ldflags '-s -w -X github.com/cli/cli/v2/internal/build.Version=2.104.0-niuu.1 -X github.com/cli/cli/v2/internal/build.Date=2026-11-12' \
        -o /out/gh ./cmd/gh

# ---------------------------------------------------------------------------
# glab v1.128.0 is the first release with brotli 1.2.7 (GO-2026-6888). Its
# release binaries may predate Go 1.27.4 (GO-2026-6809, GO-2026-6859), so build the
# same release from source with Go 1.27.4; the module proxy download is verified
# against sum.golang.org. Return to the release .deb once one is built with a
# patched Go.
# ---------------------------------------------------------------------------
FROM --platform=$BUILDPLATFORM golang:1.27.4-alpine3.23@sha256:f70850ef6ce341e8b6427f677049145d63c0b7ce002d4d7e3d464828b1b96dcd AS glab-build
ARG TARGETARCH
ARG GLAB_VERSION=1.128.0
RUN cd "$(go mod download -json gitlab.com/gitlab-org/cli@v${GLAB_VERSION} | sed -n 's/.*"Dir": "\(.*\)".*/\1/p')" \
    && CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH go build -trimpath \
        -ldflags "-s -w -X main.version=${GLAB_VERSION}-niuu.1" \
        -o /out/glab ./cmd/glab

# ---------------------------------------------------------------------------
# Runtime — Node.js stays (needed for claude-code/codex CLI at runtime)
# ---------------------------------------------------------------------------
FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd


LABEL org.opencontainers.image.title="skuld"
LABEL org.opencontainers.image.description="Skuld — remote AI coding session broker (Claude Code, Codex, Grok, OpenCode, DeepSeek Harness)"
LABEL org.opencontainers.image.vendor="Niuu Labs"
LABEL org.opencontainers.image.licenses="Apache-2.0"
LABEL org.opencontainers.image.source="https://github.com/niuulabs/volundr"

# Prevent interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Copy the dependency venv before the daily OS refresh below, so that refresh
# does not rebuild (and make every session node re-pull) this large layer.
ENV VIRTUAL_ENV=/opt/venv
COPY --from=builder /opt/venv /opt/venv
# Repository startup hooks also need the pinned tooling installer at runtime.
COPY --from=builder /usr/local/bin/uv /usr/local/bin/uv
ENV PATH="$VIRTUAL_ENV/bin:$PATH"

# CI passes the UTC date, so the registry layer cache cannot keep this upgrade
# (and the security fixes it pulls) for more than a day.
ARG OS_PACKAGES_REFRESH=
# Install runtime dependencies. The upgrade picks up base-image security
# fixes (glibc, gnupg) published after the pinned digest was cut.
# bubblewrap: Codex looks for bwrap on PATH at startup for its Linux sandbox.
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    bubblewrap \
    curl \
    ca-certificates \
    git \
    file \
    iproute2 \
    jq \
    libatomic1 \
    tmux \
    vim \
    python3 \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# The Ubuntu rock ships Pebble as its service manager. Skuld runs its own
# entrypoint and never starts it, so drop the unused binary and its Go CVEs.
RUN rm -f /usr/bin/pebble

# Install Node.js 24 LTS (pinned keyring + apt source instead of curl|bash)
RUN curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key \
    -o /usr/share/keyrings/nodesource.asc \
    && echo "deb [signed-by=/usr/share/keyrings/nodesource.asc] https://deb.nodesource.com/node_24.x nodistro main" \
    > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# GitHub CLI (gh): sessions open and inspect PRs with it.
COPY --from=gh-build /out/gh /usr/local/bin/gh
RUN gh --version

# GitLab CLI (glab): the GitLab counterpart of gh. /usr/bin is the path the
# release .deb used and the OpenShell egress policies name.
COPY --from=glab-build /out/glab /usr/bin/glab
RUN glab --version

# ARG values do not cross stages; TARGETARCH must be declared again here.
ARG TARGETARCH

# Upgrade npm and install the CLI tools from checked-in lockfiles.
COPY containers/node/npm-bootstrap/package.json containers/node/npm-bootstrap/package-lock.json containers/node/npm-bootstrap/replace-nested.sh /opt/npm-bootstrap/
COPY containers/skuld/npm-tools/package.json containers/skuld/npm-tools/package-lock.json /opt/skuld-tools/
RUN cd /opt/npm-bootstrap \
    && GROK_HOME=/tmp/grok-install npm ci --omit=dev --libc=glibc --cache /tmp/npm-cache \
    && rm -rf /tmp/npm-cache /tmp/grok-install \
    && sh /opt/npm-bootstrap/replace-nested.sh /opt/npm-bootstrap node_modules/npm/node_modules glob minimatch path-scurry postcss-selector-parser +@isaacs/nonrecursive-glob-match \
    && rm -rf /usr/lib/node_modules/npm \
    && ln -s /opt/npm-bootstrap/node_modules/npm /usr/lib/node_modules/npm \
    && ln -sf /usr/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && cd /opt/skuld-tools \
    && GROK_HOME=/tmp/grok-install npm ci --omit=dev --libc=glibc --cache /tmp/npm-cache \
    && rm -rf /tmp/npm-cache /tmp/grok-install \
    && ln -sf /opt/skuld-tools/node_modules/.bin/claude /usr/local/bin/claude \
    && ln -sf /opt/skuld-tools/node_modules/.bin/codex /usr/local/bin/codex \
    && ln -sf /opt/skuld-tools/node_modules/.bin/opencode /usr/local/bin/opencode \
    && ln -sf /opt/skuld-tools/node_modules/.bin/grok /usr/local/bin/grok \
    && ln -sf /opt/skuld-tools/node_modules/.bin/pi /usr/local/bin/pi

# Grok Build CLI (ACP stdio transport and the xAI device sign-in) ships from the
# @xai-official/grok npm package above. Sessions authenticate with XAI_API_KEY or
# the ~/.grok/auth.json the platform mounts after a wizard sign-in.

# Pinned Muse is shared with the OpenShell image.
COPY containers/skuld/install-muse.sh /tmp/install-muse.sh
RUN sh /tmp/install-muse.sh "$TARGETARCH" && rm /tmp/install-muse.sh

# Pinned Antigravity CLI for Gemini sessions (ACP over stdio) and the Google sign-in
# the login worker runs. Sessions read ~/.gemini/antigravity-cli/antigravity-oauth-token,
# the file the platform mounts after a wizard sign-in.
COPY containers/skuld/install-agy.sh /tmp/install-agy.sh
RUN sh /tmp/install-agy.sh "$TARGETARCH" && rm /tmp/install-agy.sh

# Create app user with UID 1000 (matches helm chart runAsUser)
RUN existing=$(getent passwd 1000 | cut -d: -f1) && \
    [ -n "$existing" ] && userdel -r "$existing" || true && \
    useradd -m -s /bin/bash -u 1000 skuld && \
    groupadd -r sandbox && \
    useradd -m -s /bin/bash -g sandbox sandbox

# Copy entrypoint
COPY containers/skuld/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

# OpenShell local Docker proof bootstrap: starts the installed broker and exits
# after its health endpoint is ready, leaving the sandbox resident.
COPY scripts/openshell-run-installed-skuld.sh /usr/local/bin/openshell-run-installed-skuld
RUN chmod +x /usr/local/bin/openshell-run-installed-skuld

# Set working directory
WORKDIR /app

# Install the project last, into the dependency venv: a source edit then ships
# only this small layer. Dependencies are already present from the lockfile.
RUN --network=none --mount=type=bind,from=project,source=/dist,target=/tmp/dist \
    uv pip install --python /opt/venv/bin/python --no-deps --no-cache --offline /tmp/dist/*.whl

# Fail the image build if an advertised CLI is missing or cannot execute.
RUN claude --version && codex --version && opencode --version && grok --version && pi --version && muse --version && agy --version \
    && bwrap --version

# Switch to non-root user
USER skuld
RUN --network=none --mount=type=bind,source=tests/container/mesh_runtime.py,target=/tmp/verify_mesh.py \
    python /tmp/verify_mesh.py
RUN --network=none --mount=type=bind,source=tests/container/observability_runtime.py,target=/tmp/verify_observability.py \
    python /tmp/verify_observability.py

# Expose broker port (nginx is the entry point at 8080)
EXPOSE 8081

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:8081/health || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
