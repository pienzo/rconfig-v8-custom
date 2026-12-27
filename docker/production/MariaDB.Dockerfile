# SPDX-License-Identifier: GPL-3.0-or-later
# Build the original gosu 1.20 source with a supported, patched Go toolchain.
# No compiler, Git client or build cache enters the MariaDB runtime.
FROM golang:1.27.5-alpine3.25 AS gosu-builder
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
WORKDIR /src/gosu
RUN set -eux; \
    apk add --no-cache git ca-certificates; \
    test "$(go env GOVERSION)" = go1.27.5; \
    test "$(go env GOOS)/$(go env GOARCH)" = linux/amd64; \
    git init; \
    git fetch --depth 1 https://github.com/tianon/gosu.git 29b939aa5bd4dc588af765b8248f6e39150d2565; \
    git checkout --detach FETCH_HEAD; \
    test "$(git rev-parse HEAD)" = 29b939aa5bd4dc588af765b8248f6e39150d2565; \
    go mod download; \
    go mod verify; \
    test -z "$(git status --porcelain)"; \
    mkdir -p /out/evidence; \
    GOPROXY=off go build -mod=readonly -trimpath -ldflags '-d -w' -buildvcs=true -o /out/gosu .; \
    test "$(/out/gosu --version)" = '1.20 (go1.27.5 on linux/amd64; gc)'; \
    go version -m /out/gosu > /out/evidence/build-info.txt; \
    grep -F 'vcs.revision=29b939aa5bd4dc588af765b8248f6e39150d2565' /out/evidence/build-info.txt; \
    grep -F 'vcs.modified=false' /out/evidence/build-info.txt; \
    test -z "$(git status --porcelain)"; \
    git archive --format=tar.gz --output=/out/evidence/gosu-source.tar.gz HEAD; \
    GOPROXY=off go mod vendor; \
    git diff --exit-code -- go.mod go.sum; \
    tar -czf /out/evidence/gosu-vendor.tar.gz vendor; \
    cp LICENSE /out/evidence/gosu-LICENSE; \
    cp /usr/local/go/LICENSE /out/evidence/go-LICENSE; \
    printf '%s\n' \
        'gosu source: https://github.com/tianon/gosu/tree/29b939aa5bd4dc588af765b8248f6e39150d2565' \
        'Go toolchain source: https://go.dev/dl/go1.27.5.src.tar.gz' \
        'Compiler: golang:1.27.5-alpine3.25; CGO disabled; module checksums verified.' \
        > /out/evidence/SOURCES.txt

FROM mariadb:10.11.20-noble
# Keep the server, entrypoint, UID/GID and data directory of the official image.
RUN set -eux; \
    apt-get update; \
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --only-upgrade login passwd; \
    for pkg in login passwd; do \
        dpkg --compare-versions "$(dpkg-query -W -f='${Version}' "$pkg")" ge '1:4.13+dfsg1-4ubuntu3.4'; \
    done; \
    rm -rf /var/lib/apt/lists/*
COPY --from=gosu-builder --chown=0:0 --chmod=0755 /out/gosu /usr/local/bin/gosu
COPY --from=gosu-builder --chown=0:0 /out/evidence/ /usr/share/doc/rconfig-gosu/
RUN set -eux; \
    test "$(stat -c '%u:%g:%a' /usr/local/bin/gosu)" = '0:0:755'; \
    test "$(gosu --version)" = '1.20 (go1.27.5 on linux/amd64; gc)'; \
    test "$(id -u mysql)" -ne 0; \
    test "$(gosu mysql id -u)" = "$(id -u mysql)"; \
    test "$(gosu mysql id -g)" = "$(id -g mysql)"; \
    mariadbd --version | grep -F '10.11.20-MariaDB'
ARG SOURCE_REVISION=unknown
LABEL org.opencontainers.image.revision="${SOURCE_REVISION}" \
      org.rconfig.custom.infrastructure-role="db"
