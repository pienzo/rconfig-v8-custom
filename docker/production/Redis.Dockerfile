# SPDX-License-Identifier: GPL-3.0-or-later
# Preserve the official Redis runtime and update only its Alpine OS layer.
FROM redis:7.4.12-alpine3.22
RUN set -eux; \
    apk upgrade --no-cache; \
    for spec in busybox:1.37.0-r24 busybox-binsh:1.37.0-r24 ssl_client:1.37.0-r24 \
        libcrypto3:3.5.10-r0 libssl3:3.5.10-r0; do \
        pkg="${spec%:*}"; minimum="${spec#*:}"; \
        apk info -e "$pkg"; \
        version="$(apk info -v | sed -n "s/^$pkg-\\([0-9].*\\)$/\\1/p")"; \
        test -n "$version"; \
        case "$(apk version -t "$version" "$minimum")" in '='|'>') ;; *) exit 1 ;; esac; \
    done; \
    redis-server --version | grep -F 'v=7.4.12 '
ARG SOURCE_REVISION=unknown
LABEL org.opencontainers.image.revision="${SOURCE_REVISION}" \
      org.rconfig.custom.infrastructure-role="redis"
