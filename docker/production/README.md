# Production candidate — installation contract (increment under review)

This is **not** a production installer or an approved deployment. The existing
synthetic bootstrap, role entrypoint and staging Compose files are unchanged.
Issue #403 records successful fresh synthetic installation, login and GUI smoke.
Issue #404 implements the first separate operational packaging increment.

## Configuration

The root-only provisioner requires an explicit HTTPS origin and an optional IANA
timezone (default UTC). An origin is an ASCII hostname or IPv4 literal, optional
port, no path or userinfo; IPv6 URL literals are deferred. The origin is a
configuration input, not a certificate or proof of network ownership. The
first-start secure-cookie/HTTPS settings do not terminate TLS by themselves.

```sh
python3 docker/production/provision.py --check \
    --app-url https://rconfig.example.invalid --timezone Europe/Rome
# On an explicitly approved fresh target, repeat with --create.
```

The check writes nothing. Creation refuses any existing destination (including
a partial earlier attempt or symlink). It creates only the fixed
`/etc/rconfig-v8-custom` private directory and independent strong application,
MariaDB, Redis and future administrator credentials. Configuration and admin
secret are root:33 mode 0640 under private root:root 0700 directories; infra
secrets are root:root 0600. The final root-owned `provisioned-v1` marker is
durable and written last; **it does not indicate application installation**.
No service, schema, user account, listener, TLS certificate or firewall rule is
created by this script. An interrupted attempt requires operator inspection;
do not blindly delete or re-run. Never print, commit or send secret values.

The separate `compose.production.yaml` describes **only database and Redis**,
on an internal network with no published ports. Both references must be supplied
explicitly via `RCONFIG_DB_IMAGE` and `RCONFIG_REDIS_IMAGE`. Pulls are forbidden.
The final deployment installer must verify the image identity against the
reviewed release manifest before using those references; this Compose fragment
does not authenticate image origin on its own. It reuses the already tested
secret-only Redis loader. Do not start production infrastructure until the
remaining installation gates are implemented and the target reviewed.

## Explicit first-install bootstrap overlay

Issue #406 introduces `compose.production-bootstrap.yaml` and the separate
production CLI driver. This is a review candidate, not an installed release.
The shared first-install primitives now use an explicit profile; existing
synthetic callers retain the staging profile. The production profile accepts
only the exact provisioned dotenv format, HTTPS origin, locked-down feature
flags, unprivileged UID 1000:GID 33, log-only mail and protected administrator
secret. Fresh dedicated schema and both empty Redis DBs are checked before
and after claiming the one-shot attempt. Before loading Laravel the driver also
compares the persistent storage entries to the immutable image skeleton. Production uses
`.production-bootstrap-attempt` and `.production-bootstrap-complete`; staging
records cannot authorize production or vice versa. A failed/interrupted run
must not be retried on the same state.

The disposable hosted integration will exercise actual MariaDB migrations,
strict admin replacement, mail sealing, and refusal without approval or on
replay. The initial local login identity is
`rconfig-admin@example.invalid`; the independently generated secret remains
outside Git, mounted only in the bootstrap service. Do not mount it into
Apache, Horizon or scheduler. Transfer the credential securely to the
authorized operator and rotate after the first approved HTTPS login.

After a separately reviewed host/image/volume/recovery preflight, the default
bootstrap service command is `--check`; `--apply` additionally requires
`RCONFIG_PRODUCTION_BOOTSTRAP_APPROVAL=operator-reviewed-v1` for that one-shot
invocation. Compose must use the dedicated production project and protected
external files. Never start the normal image default installer as an
alternative. Neither a completion marker nor the config marker is proof of
host isolation, TLS, a restore test, application readiness or release approval.
No production role/port or managed sender is started by this overlay.

## Required before the first customer release

Managed SFTP is required, not deferred. Commissioning must retain the actual
tested quota, identity, grant, manifest, admission, publisher, worker and
timer/revocation boundaries. Initial configuration is dormant by design;
neither Managed nor Local Presence nor external notifications activate on
installation.

1. Accept the production-specific one-shot bootstrap candidate (#406) in CI and
   on the reviewed release VM; independent host/image/volume/recovery verification
   and rollback remain required. No default installer or rekey.
2. Versioned split-role Compose: correct stop signals, worker UID/GID and
   readiness, persisted storage, tightly scoped backend network. Separate
   approved ingress/TLS and explicit network/device destinations; do not make
   database or Redis reachable externally. Synthetic RC's port on a solely
   internal bridge was not usable; SSH forwarding was test-only.
3. Managed SFTP commissioning: dedicated XFS with kernel byte/inode enforcement,
   distinct Unix identities, sibling chroots, keys, signed grants, manifest-last
   delivery, controlled publisher, reader-only publication mount and pinned
   controller identity, explicitly approved per-device timers plus revocation.
   Keep the tested native helper and no automatic disk format, overwrite,
   sender enrollment, remote listener, retention or deletion. A sender must
   implement the grant/manifest protocol; arbitrary bare-file uploads are
   Local Presence evidence, never verified Managed SUCCESS.
4. Native backup and Local Presence configuration, separate explicit source/
   channel activation and official provider approvals; no real messages
   before approved provider test. WhatsApp drafts alone are not delivery.
5. Exact pinned image bundle, installation/upgrade/restart/rollback runbook,
   protected coordinated backup/restore, relevant integrated tests and G1–G6
   review. License and dependency triage remain open.

No deployment, production tag, registry publish or provider access is authorized
by this increment.
