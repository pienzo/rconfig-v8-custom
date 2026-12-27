# SPDX-License-Identifier: GPL-3.0-or-later
# Candidate only: production packaging later pins the built image identity.
FROM python:3.12.16-slim-trixie AS runtime
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get upgrade -y --with-new-pkgs \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssh-server openssh-client openssl passwd util-linux \
    && rm -f /etc/ssh/ssh_host_* \
    && rm -rf /var/lib/apt/lists/* \
    && install -d -o root -g root -m 0755 /run/sshd /opt/f02/portable /opt/f02/publisher
COPY portable/requirements.amd64-py312.txt /opt/f02/requirements.txt
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r /opt/f02/requirements.txt \
    && python -m pip check
COPY publisher/publish.py publisher/controller.py publisher/issue_grant.py /opt/f02/publisher/
COPY portable/inbox.py portable/session.py portable/sender_binding.py portable/sftp_wire.py portable/budget.py portable/provision.py /opt/f02/portable/
COPY portable/sshd_config /etc/ssh/f02_sshd_config
COPY portable/subsystem.sh /opt/f02/subsystem
RUN chown -R root:root /opt/f02 /etc/ssh/f02_sshd_config \
    && chmod -R go-w /opt/f02 /etc/ssh/f02_sshd_config \
    && chmod 0555 /opt/f02/subsystem
# No accounts, key material, test fixture, port publishing or implicit setup.
# Mount/provision protected state and users only inside this dedicated service.
ARG SOURCE_REVISION=unknown
LABEL org.opencontainers.image.revision="${SOURCE_REVISION}"
EXPOSE 2222
ENTRYPOINT ["/usr/sbin/sshd", "-D", "-e", "-f", "/etc/ssh/f02_sshd_config"]

FROM runtime AS ci
COPY portable/test_inbox.py portable/test_session.py portable/test_wire.py portable/test_authenticated.sh /opt/f02/portable/
COPY portable/coordinator.py portable/test_budget.py portable/check_coordinator.py portable/test_provision.py /opt/f02/portable/
