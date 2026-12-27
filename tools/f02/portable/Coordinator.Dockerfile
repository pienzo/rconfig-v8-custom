# SPDX-License-Identifier: GPL-3.0-or-later
# Candidate only; Compose must pin a reviewed matching application image.
ARG RCONFIG_APP_IMAGE
FROM ${RCONFIG_APP_IMAGE}
USER root
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --with-new-pkgs \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends python3 openssl passwd \
    && test "$(dpkg-query -W -f='${db:Status-Status}' linux-libc-dev 2>/dev/null || true)" != installed \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o root -g root -m 0755 /opt/f02/portable /opt/f02/publisher
COPY publisher/publish.py publisher/issue_grant.py publisher/controller.py /opt/f02/publisher/
COPY portable/inbox.py portable/session.py portable/sender_binding.py portable/budget.py portable/coordinator.py portable/provision.py /opt/f02/portable/
RUN chown -R root:root /opt/f02 && chmod -R go-w /opt/f02
ARG RCONFIG_APP_BASE_ID=unknown
LABEL org.rconfig.custom.base-image-id="${RCONFIG_APP_BASE_ID}"
WORKDIR /opt/f02
STOPSIGNAL SIGTERM
ENTRYPOINT ["/usr/bin/python3", "-E", "-s", "-B", "-m", "portable.coordinator"]
CMD []
