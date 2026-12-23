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

The disposable hosted integration in #407 passed actual MariaDB migrations,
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

## Dormant split-role Compose overlay

Issue #408 adds `compose.production-roles.yaml`, enabled explicitly using the
`roles` profile with the infrastructure overlay. The first-install overlay is
only for the one-shot bootstrap; ordinary roles must never receive the admin
password mount. The source-built image entrypoint is overridden per role.
The protected provisioner dotenv contract is shared with first-install; any
extra ambient configuration, uncompleted/foreign marker, mismatched prepared
hard link, unexpected nested mount, default seeded administrator, migration
ledger mismatch or inaccessible authenticated Redis/DB prevents startup.
No migration, rekey, ownership repair or storage copy-up occurs during a role
start. The roles use the same persistent storage volume; the application
root and dotenv are read-only. Apache has a narrow capability set and root
parent only; PHP worker and scheduler run directly as UID1000:GID33.

The app healthcheck tests local HTTP response (not external HTTPS); Horizon
checks its live status and scheduler health checks its PID1 command. The
disposable integration additionally requires a genuine scheduler tick, verifies
mounts/process identities and stops/recreates all roles without changing the
database/admin/key/completion identity. The internal-only network remains
intentionally unreachable by client/browser: no host ports, no external
network, no SFTP listener, no publication mount and no provider activation.
The first release **must** validate approved ingress/TLS, native device egress,
and explicit Managed/Local Presence profiles. The separate HTTPS and Managed
candidates below extend the closed base without changing its defaults. Do not edit the
dormant dotenv contract ad hoc to enable features.

The service launch contract is explicit: combine the production infra and
role files, select both `infra` and `roles` profiles, and target only
`app horizon scheduler` **after** independently attested successful bootstrap.
An operator can invoke `ROLE --check` as a one-shot service to run the preflight
without starting regular processes. These are candidate Compose building blocks,
not an approved production installer. A successful role exit in CI uses empty
queues: stop scheduling and any new job intake, drain Horizon (native backup
jobs can last up to 24 h), then stop Horizon and Apache before stopping the
datastores. The 120-second Horizon stop grace is not a guarantee of safe
termination with active jobs. Preserve the coordinated backup/recovery state.

## Offline Managed SFTP host commissioning

Issue #410 adds the fresh Debian 12/13 production host tooling to the same
reviewed publisher implementation tested in staging (not an alternate SFTP
service or new receipt authority). It is deliberately separate from Compose:
the XFS filesystem, Unix UID quotas and isolated OpenSSH chroots live on the host.

Before any host change, approve the separate XFS volume mounted at
`/var/lib/rconfig-f02` (root:root 0755, protected ancestors), byte/inode quota
enforcement and sizing, dedicated publisher/sender accounts, exclusion from
ordinary SSH and all interactive logins, root-only bindings, per-sender public
keys, signing and host keys, and the explicit private listener address/port.
Use the exact schemas and permissions in
[the publisher runbook](../../tools/f02/publisher/README.md).
The OS-supplied SSH runtime directory, OpenSSH, Python, compiler and kernel
headers must be available. Preserve existing identity/grant/claim data: this
procedure is for a **fresh** volume and tool installation only, not upgrade
or recovery. Do not copy private keys into Git or the release archive.

After independently verifying the release source and installing it into a
root-owned, non-group/world-writable directory, use the following command forms
one at a time (reviewed source is the working directory):

```text
/usr/bin/python3 -E -s -B tools/f02/publisher/install.py --check
/usr/bin/python3 -E -s -B tools/f02/publisher/install.py --apply-offline
/usr/bin/python3 -E -s -B /usr/local/lib/rconfig-f02/commission.py --check <approved-IP> <approved-port>
/usr/bin/python3 -E -s -B /usr/local/lib/rconfig-f02/commission.py --apply-offline <approved-IP> <approved-port>
```

The installer copies only reviewed modules and the two dormant unit templates,
compiles the existing C probe, and writes the root-only `installed-v1` marker.
No package install, daemon reload, account changes, quota changes, format,
overwrite, enable, start or cleanup. The install check verifies source,
destinations and required executables, not successful compilation; apply does
the local compile. The commissioning check repeats the actual provisioner input
checks and verifies dedicated storage, reserves, aggregate hard-byte-limit budget
and the native XFS quota state for every enrolled UID. Apply builds the existing
chroots and verifies all selected paths and live quotas again, then writes
`commissioned-v1` (root:root 0400). The additional marker is not a listener,
network/firewall, actual sender, receipt or release approval. A partial failure
must be reconciled privately; never auto-remove or overwrite files or re-run
against partially created state. No application role, controller pin or timer
approval is created here. Runtime configuration and approvals are next.

## Explicit Managed production application profile

Issue #412 joins the accepted production roles and commissioned host. Use
only after successful production bootstrap, exact reviewed images, host XFS
commissioning and independent approval of the deployment. The original
`config/.env` remains dormant and is never overwritten. From a reviewed
root-protected release source, check and then explicitly prepare:

```text
/usr/bin/python3 -E -s -B docker/production/managed.py --check-config
/usr/bin/python3 -E -s -B docker/production/managed.py --prepare-config
```

Preparation reads the installed tool and commissioning markers, the exact
dormant dotenv, and the commissioned publisher's protected Ed25519 key;
only the public key is put into the new `.env.managed`. It preserves APP_KEY,
DB/Redis identity, origin, timezone and all other settings, generates one
independent receipt HMAC key, and enables only the five strict Managed
runtime/queue/trusted-receipt/finalization gates. The protected approval
file binds the exact dotenv by SHA-256. Notifications, Local Presence and
catch-up remain disabled. No key values are printed. Existing config,
approval, automation or pin state refuses fresh preparation. Interrupted
preparation requires reconciliation, not regeneration or overwrite.
Preserve the HMAC with DB/Redis and publication identity during restore.

Drain and stop existing roles and confirm no pending deliveries before any
profile transition; do not combine this overlay with the bootstrap file.
Use the same production project, volumes and infrastructure and explicitly
combine the three Compose files:

```text
docker compose --env-file /dev/null -f compose.production.yaml -f compose.production-roles.yaml -f compose.production-managed.yaml --profile infra --profile roles ...
```

Use the reviewed local image environment variables as for dormant roles.
First run the individual role `--check` preflights, then start app, Horizon,
and scheduler only after approval. Each role checks the identical completed
bootstrap, authenticated DB/Redis and exact managed configuration/approval.
Only UID1000:GID33 Horizon receives `/var/lib/rconfig-f02/published` at
`/run/rconfig-f02/published`, read-only, no nested mounts. Neither application
nor scheduler receives this mount. No sender/private key, host quarantine,
Docker socket, bootstrap secret or ingress is mounted. The publisher-private
directories under the published root remain inaccessible to its reader UID
by existing Unix permissions.

After confirming the actual healthy Horizon container ID and reviewed local
image ID (full IDs, not tags or names), separately check and pin it:

```text
/usr/bin/python3 -E -s -B docker/production/managed.py --check-reader --container-id <full-ID> --image-id <sha256:full-ID>
/usr/bin/python3 -E -s -B docker/production/managed.py --pin-reader --container-id <full-ID> --image-id <sha256:full-ID>
```

The check revalidates the protected managed config, approved public key,
expected production project/role, the exact read-only mounts and storage
volume, live image/container identity and actual managed role preflight.
The pin is the existing controller's root-only `controller.json` format.
No overwrite, discovery by wildcard, automatic re-pin or timer activation.
If Horizon is recreated the old pin refuses even when the image is identical.
Stop/disable automation and reconcile outstanding grants, admissions and
receipts before archiving the previous pin and approving a new exact ID;
never delete ledger or publisher state to recover. Remove or preserve the
timer approval directory under a separate reviewed stopped-host procedure
before pinning. An existing timer approval directory prevents fresh pinning.
A successful pin is not authority to start a sender listener or unattended
timer: independent firewall/account/host-key/quotas/sender and per-device
rule/automation review is required. Existing tested timer/approval contract
remains unchanged. The disposable CI uses a synthetic commissioning marker
and key solely to exercise the real production container bridge; it does not
attest a commissioned physical volume or real SFTP sender.


## Explicit direct HTTPS application ingress (#414)

Only after bootstrap and approval of the deployment's network and certificate,
combine `compose.production-https.yaml` after the production infra,
roles and (if used) Managed overlay. A modern Compose implementation supporting
`gw_priority` is required. Set the same reviewed image references as before,
and two explicit variables:

- `RCONFIG_HTTPS_BIND_IP`: the actual approved IPv4 address on the host
  (loopback is supported; no wildcard or IPv6 bind).
- `RCONFIG_HTTPS_PORT`: the port in the provisioned canonical `APP_URL`
  (443 if omitted). For example, an origin
  `https://rconfig.example.invalid:18443` requires port 18443.

Have the operator install a trusted certificate chain (leaf first, including
required intermediates) and matching unencrypted private key outside Git:
`/etc/rconfig-v8-custom/tls/fullchain.pem` root:root 0444 and
`/etc/rconfig-v8-custom/tls/privkey.pem` root:root 0400, in a root-only 0700
directory. The certificate must identify the configured DNS name or IPv4
literal in SAN, be currently valid, and be trusted by clients. Preflight checks
leaf identity, dates, key compatibility, exact bind mount modes and Apache
syntax; it does not establish client trust or verify ownership of the chosen
address. Never ship a customer private key or generate/trust a real certificate
automatically. Supply the certificate and key atomically while the app is
stopped; recreate app to pick up renewed files, without recreating Horizon
or changing the controller pin. A changed origin requires a reviewed
configuration transition including any Managed approval fingerprint.

Example command forms, with exported approved values and reviewed local images:

```text
docker compose --env-file /dev/null -f compose.production.yaml -f compose.production-roles.yaml -f compose.production-managed.yaml -f compose.production-https.yaml --profile infra --profile roles run --rm --no-deps app app --check
docker compose --env-file /dev/null -f compose.production.yaml -f compose.production-roles.yaml -f compose.production-managed.yaml -f compose.production-https.yaml --profile infra --profile roles up -d --no-deps --wait app
```

Omit the Managed file for the dormant profile. Do not mix with bootstrap; drain
and stop the relevant live role before profile/certificate changes. Only app
joins a second bridge and publishes TCP 8443 (TLS 1.2/1.3) to the explicit
host IP/port. Its HTTP listener remains confined to container loopback for the
existing liveness check; the other services stay solely on the internal
backend. The app rejects mismatched HTTP Host headers; Laravel's secure cookie
and forced HTTPS origin remain enabled. No proxy forwarding or extra image,
no automatic ACME, SFTP or provider activation. The added bridge **allows app
egress**; it is not an egress firewall. The operator must approve the private
network exposure and manage perimeter policy. Native device worker egress is
a separate optional profile (below). Client access requires DNS/address routing and
certificate trust; never bypass certificate verification.

Hosted integration reuses the already bootstrapped database and Managed
fixture. It tests deliberate misconfigurations, direct trusted TLS and login
with disposable credentials and orderly stop, without enabling providers,
opening a real sender listener or attesting any customer host. Actual release
VM acceptance and operational recovery are still required.

## Opt-in native Core backup worker connectivity (#416)

After the appropriate dormant or Managed profile (and optional HTTPS overlay),
add `-f compose.production-native.yaml` before the existing profile and
service arguments. This is additive and uses the same canonical project,
images, volumes and DB/Redis credentials. For example, with approved local
image references already set:

```text
docker compose --env-file /dev/null -f compose.production.yaml -f compose.production-roles.yaml -f compose.production-managed.yaml -f compose.production-native.yaml --profile infra --profile roles config --quiet
```

Omit the Managed file for dormant operation; include the HTTPS file before the
native overlay if direct HTTPS is configured. Use Compose with `gw_priority`
support. Only Horizon joins the additional noninternal `device_egress` bridge,
with its preferred default gateway; its internal backend connection, nonroot
identity, read-only root filesystem, capabilities and Managed read-only
publication mount are unchanged. No new published ports. The native Core
download jobs continue using the existing queues and device SSH/template
settings; no alternate downloader or device authentication is introduced.
This enables worker-side connections; it does not attest every synchronous
web-side reachability check or vendor template.

The extra bridge enables egress for the **whole Horizon container**, including
other workers in its network namespace. It is not a per-device or per-job
firewall. The operator must approve destination networks, routing, firewall
and DNS policy, including avoiding overlapping Docker subnets. No real device
or provider is automatically enrolled or contacted. Without the overlay,
the original worker has only the internal backend.

Before changing profiles, stop new dispatch and Managed timers, revoke timer
approvals and reconcile pending grants, admissions and receipts, drain queues
and stop Horizon. Review the merged Compose configuration and the route before
starting the changed worker. Use the existing exact-reader enrollment
procedure above after any Managed Horizon recreation (archive the stale pin
under the reviewed stopped-host procedure; never automatically overwrite it).
Reverting to the original profile likewise recreates Horizon and requires a
new approved pin. Do not remove persistent volumes to switch network profiles.

The disposable hosted integration compares the entire normalized Compose
services in dormant and Managed+HTTPS combinations, uses the real worker and
native queued SSH download against a one-command isolated synthetic fixture,
checks persisted file content and separate receipt histories, and verifies
orderly stop. It does not activate Managed SFTP, Local Presence, production
device targets or notification providers.

## Opt-in Local Presence (metadata-only) (#418)

This is separate from signed Managed SFTP receipts and can be combined with
Managed, native worker connectivity and direct HTTPS. It observes files deposited
by an already approved external system (including an existing FTP/FTPS/SFTP
service). It does not configure or start that service.

After bootstrap, the operator reviews the source tree and makes the dedicated
host directory `/var/lib/rconfig-local-presence` available, root:33 mode 0750.
Use a dedicated directory or filesystem containing only approved backup data,
not the filesystem root, database, app storage, secrets or Managed trees. Keep
its ancestors and mount topology operator-controlled; avoid symlinks and
nested mounts. Ensure the per-device subdirectories and metadata are accessible
to uid 1000 / gid 33, without granting write access to the application. The
read-only bind appears only in Horizon. Existing external uploaders retain
separate host-side permissions; no ownership changes to existing files are
performed by rConfig.

Only after approving that specific directory, create the previously absent
`/etc/rconfig-v8-custom/secrets/presence_runtime_approval` as a regular
root:root 0444 file with exactly `local-presence-production-v1` followed by
one newline. Do not mount arbitrary PHP or edit production dotenv files.
The marker and the explicit overlay activate scheduled and manual gates for
all roles, not catch-up or notifications. The approval is not an attestation of
the source service, backup content or recovery.

Add `-f compose.production-presence.yaml` after the selected overlays, e.g.:

```text
docker compose --env-file /dev/null -f compose.production.yaml -f compose.production-roles.yaml -f compose.production-managed.yaml -f compose.production-presence.yaml --profile infra --profile roles config --quiet
```

With the selected local images, TLS/network options and operator approval, use
role `--check` preflights before creating the live roles. Local Presence tasks
use root alias **local_backups**, with an optional relative folder such as
`router01`; use glob or regex, minimum bytes, age, quiet period and deadline as
needed. Saving creates an inactive rule. Verify Now is a temporary metadata
diagnostic; scheduled checks need explicit activation. A PRESENT result does
not certify transfer completion, file contents or restorability and cannot
produce a Managed admission or receipt.

Use the same queue drain, timer revocation and stop procedure before adding
or removing the profile. Recreate all three application roles and re-enroll
the exact new Managed reader (if used), after archiving the stale pin under the
approved stopped-host procedure. Before removing the overlay, suspend active
Local Presence rules and reconcile pending observations; after stopping roles,
remove the approval using the operator's reviewed procedure. Do not delete the
source tree, prior history or volumes. Catch-up stays OFF.

Hosted CI exercises the combined real roles using a synthetic file and
existing synthetic device, manual and scheduled observations, an absent file,
Managed reader re-enrollment, read-only and worker-only refusal tests, and
unchanged unrelated ledgers. This is not customer-host or upload-service
acceptance.

## Opt-in backup notifications (#421 accepted in hosted CI)

Keep Core mail on the log transport. The separate notification transports use
authenticated SMTPS, Telegram Bot API and approved WhatsApp Cloud API templates.
No provider is enabled by bootstrap. Use the existing renderer and durable
delivery ledger; accepted means provider acceptance, not delivery confirmation.
An uncertain or sending outcome is **not retried automatically**.

Prepare a root-owned 0600 JSON input in a protected root-owned directory,
outside Git and the bundle. This is the format (replace placeholders privately,
use UTC floors **in the future**, and omit unselected source/channel sections):

```json
{
  "version": 1,
  "settings": {
    "custom-backup-notifications": {
      "enabled": true,
      "f02_from_utc": "YYYY-MM-DD HH:MM:SS",
      "local_presence_enabled": true,
      "local_presence_from_utc": "YYYY-MM-DD HH:MM:SS",
      "local_presence_events_email": "presence.present,presence.absent,presence.error",
      "local_presence_events_telegram": "presence.absent,presence.error",
      "local_presence_events_whatsapp": "presence.absent,presence.error"
    },
    "rconfig-native-backup-notifications": {
      "enabled": true,
      "from_utc": "YYYY-MM-DD HH:MM:SS"
    },
    "rconfig-backup-email": {
      "enabled": true, "host": "smtp.example.invalid", "port": 465,
      "mode": "smtps", "username": "REPLACE", "password": "REPLACE",
      "from": "source@example.invalid", "recipient": "sink@example.invalid"
    },
    "rconfig-telegram": {
      "enabled": true, "bot_token": "REPLACE", "chat_id": "REPLACE"
    },
    "rconfig-whatsapp": {
      "enabled": true, "policy_approved": true, "presence_policy_approved": true,
      "from_utc": "YYYY-MM-DD HH:MM:SS", "graph_version": "REPLACE",
      "access_token": "REPLACE", "phone_number_id": "REPLACE", "recipient": "REPLACE",
      "template_language": "it", "template_success": "REPLACE", "template_failed": "REPLACE",
      "template_presence_absent": "REPLACE", "template_presence_error": "REPLACE",
      "body_fields_success": "device.name,backup.status",
      "body_fields_failed": "device.name,backup.status",
      "body_fields_presence_absent": "device.name,backup.status",
      "body_fields_presence_error": "device.name,backup.status"
    }
  }
}
```

Set only keys from the five application config files named above; JSON booleans
and numeric SMTP port are typed. Managed requires its runtime overlay; Local
Presence requires its own overlay, and selected presence events must be explicit
for each enabled channel. For native/Managed outcomes an enabled channel
receives both terminal outcomes; for presence only selected events apply.
WhatsApp template names, positional mappings, recipient, graph version, language,
recipient opt-in and costs require separate operator review; the presence
templates must be distinct and accurately describe metadata observations.
Do not enable WhatsApp solely because this example exists. Empty mappings are
allowed only when matching a genuinely approved template with zero parameters.

From a trusted root-owned copy of the production tooling, review and seal
the JSON using `python3 -E -s -B notifications.py --check --input /root/approved-notifications.json`
then `--approve` instead of `--check`; add `--managed` for the Managed dotenv.
The first command checks protected inputs, structure and prospective floors;
the second exclusively creates the private profile and approval fingerprint
bound to the exact dotenv. Both leave services stopped/unchanged. The next
role preflights validate effective settings and provider preparation locally
without sending, including template mappings. No credentials in Compose
environment, command line, logs or exported bundle. The three roles receive
the same read-only profile (root:33 0440), as with the existing dotenv.

Add `-f compose.production-notifications.yaml` after the selected runtime
overlays, review normalized Compose and run each role's `--check` before
starting. The worker shares the native routed bridge; use the existing
approved HTTPS ingress for GUI test actions and restrict provider/SMTP routes
at the site firewall. No ports are published by this overlay. Native, Managed,
and Local Presence floors are independent; WhatsApp additionally has its own
floor. Catch-up stays OFF. A reboot preserves the same approved floor and
delivery ledger. Reapproval requires new prospective floors; do not lower an
activation floor to replay history.

Before changing or removing the profile, stop new dispatch and Managed timers,
drain and stop all roles, archive the private profile and approval, review
uncertain/sending deliveries, and recreate roles with the selected overlays.
Re-enroll the exact Managed reader when its container changes. Never edit the
profile in a running role or remove persistent volumes to switch profiles.
Provider access and actual message receipt still require a separately approved
customer/provider acceptance test. Hosted CI uses synthetic configuration
preparation and an actual worker against a closed loopback SMTP port, not any
external service.

## Local offline candidate bundle (#422)

The bundle utility is an **offline packaging and import tool**, not a
production installer or authorization. It keeps all existing Compose
profiles, including Managed SFTP, native backups, Local Presence, HTTPS
and notifications. No automatic pull, start, migration, secret generation,
volume export, listener, timer or registry operation is performed.

On the approved build VM, build once from a clean reviewed checkout (the
application image must have the exact `org.opencontainers.image.revision`
label). Record all three local image IDs, their origin and prior test evidence.
The tool checks the label and content IDs; it does not independently prove
that a correctly labelled image was faithfully built. Do not select arbitrary
images solely on the basis of their labels.

```sh
python3 -B docker/production/bundle.py export \
    --source /path/to/reviewed/checkout --revision FULL_COMMIT_SHA \
    --app-id sha256:APP_ID --db-id sha256:DB_ID --redis-id sha256:REDIS_ID \
    --bundle /path/to/new-private-bundle
```

The destination must not exist. The private bundle contains the exact
`git archive` source (respecting committed export-ignore attributes),
three image exports, `manifest.json`, `images.env`, the exact source copy
of `bundle.py`, and `SHA256SUMS`. Image aliases use full content IDs and
remain local; any existing conflicting alias is refused. No live container,
database, storage data, private configuration, key or sender credential is
included. Partial output is preserved on failure. Keep the approved bundle
and its `CHECKSUM_LIST_SHA256` separately, distribute that checksum-list
fingerprint over an authenticated channel independently of the files.

Before executing the bundled helper on another approved VM, verify the
checksum list against the independently authenticated fingerprint, then
verify all listed files. Use the full expected 64-hex digest in place of
the placeholder, not a digest calculated from the received copy:

```sh
cd /path/to/received-bundle &&
    printf '%s  SHA256SUMS\n' AUTHENTICATED_SHA256 | sha256sum -c - &&
    sha256sum -c SHA256SUMS &&
    python3 -B bundle.py load --bundle "$PWD" --expected-sums-sha256 AUTHENTICATED_SHA256
```

Run the commands **only if the previous verification succeeded**. The loader
rechecks every hash and exact manifest, refuses conflicting local aliases,
loads without pulling, and checks all resulting image IDs and the app
revision/platform. For a subsequent deployment preflight repeat
`check-local` instead of `load`. Do not treat checksums as publisher
signatures or as proof of review; their separately authenticated fingerprint
is essential.

Extract the verified source archive into a new root-owned protected
directory. From that directory, use the generated `images.env` rather than
floating tags; it contains only the three local image aliases. Prevent ambient
overrides of image references. Example read-only configuration preview:

```sh
env -u RCONFIG_APP_IMAGE -u RCONFIG_DB_IMAGE -u RCONFIG_REDIS_IMAGE \
    docker compose --env-file /path/to/received-bundle/images.env \
    -f compose.production.yaml -f compose.production-roles.yaml \
    --profile infra --profile roles config --quiet
```

The actual startup procedure still consists of protected provisioning,
infra and one-shot bootstrap followed by the approved runtime overlays
above. Include the HTTPS, native, Managed, Local Presence and notification
overlays as commissioned, not merely because the files are in the bundle.
Review the selected Compose structure and use the explicit role checks before
starting. Never run the default image entrypoint or reset old volumes.
Preserve the previous coherent recovery checkpoint and exact bundle before
an upgrade; rollback must restore the matching database, Redis, storage,
private configuration, app key and Managed state together.

Hosted CI reuses the already built application/DB/Redis images to exercise
archive export, checksum verification, removal and reload of only the new
aliases, and exact Compose references. It does not publish an artifact or
prove independent-host import (the tested image layers remain on the runner).
The separate approved VM rehearsal proves independent import and integrated
operation. Keep G1 licensing/dependency review and G5/G6 approvals distinct.

## Required before the first customer release

Managed SFTP is required, not deferred. Commissioning must retain the actual
tested quota, identity, grant, manifest, admission, publisher, worker and
timer/revocation boundaries. Initial configuration is dormant by design;
neither Managed nor Local Presence nor external notifications activate on
installation.

1. Production-specific one-shot bootstrap (#407) accepted in hosted CI. Accept
   on the reviewed release VM; independent host/image/volume/recovery verification
   and rollback remain required. No default installer or rekey.
2. Versioned split-role Compose: correct stop signals, worker UID/GID and
   readiness, persisted storage, tightly scoped backend network. Separate
   approved ingress/TLS and explicit network/device destinations; the HTTPS
   overlay is accepted in hosted CI; native device egress is accepted in hosted CI (#417). Do not make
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
4. Native backup and Local Presence configuration (#419 accepted), separate explicit source/
   channel activation (#421 accepted in hosted CI) and official provider approvals; no real messages
   before approved provider test. WhatsApp drafts alone are not delivery.
5. Exact pinned image bundle, installation/upgrade/restart/rollback runbook,
   protected coordinated backup/restore, relevant integrated tests and G1–G6
   review. License and dependency triage remain open.

No deployment, production tag, registry publish or provider access is authorized
by this increment.
