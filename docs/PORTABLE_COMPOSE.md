# ADR — Portable Compose deployment and guided first configuration (#424)

**Status:** approved product direction; component candidate, not an installed
or approved release. 2026-12-23. Supersedes the mandatory dedicated-host-storage
assumption for the default deployment. Existing host-managed XFS installation
remains supported as a separate optional profile and is not changed here.

## Decision and scope

The standard release should have a single Compose deployment with an
authenticated guided first-run configuration; no mandatory disk, partition,
filesystem format, XFS quotas, host sender accounts, host sshd changes, host
systemd timers, Docker socket, privileged container or external service
dependency. The target is Linux containers on compatible Docker/Compose
hosts, initially amd64. Support other architectures/engines only after tests.
A pre-existing host with unrelated workloads and ordinary free space must be
a supported deployment. Do not select, mount, partition or format host disks.

Keep Core backups/diff, Local Presence, strict Managed SFTP, existing DB
history, schedules and receipts, notification channels and template editing.
Do not turn receipt-backed checks into presence-only checks or bypass receipt
verification. Keep previous host-mode backups/rollback state intact. No
provider activation or customer deployment without authorization.

## Target composition (not wired yet)

- Compose initialization is explicit, one-shot, restart-safe, with private
  secret/config volumes, generated independent application/DB/Redis/admin
  credentials and bootstrap completion marker. Never regenerate keys on
  restart/upgrade. A failed initialization is a diagnostic/recovery state,
  not an automatic deletion or retry against a partially migrated database.
- Application, Horizon, scheduler, DB and Redis retain their split roles;
  DB/Redis only internal. Preserve direct HTTPS and optional native device
  and notification egress. Only configured ingress ports are published.
- Managed SFTP is an isolated Compose service. Keep established SSH
  authentication and use a mature reviewed protocol implementation with
  a bounded filesystem adapter; do not implement SSH crypto. Per-device
  identities inside the container, public-key authentication, no shell,
  forwarding, alternate filesystem writer or public management API. The
  adapter must validate protected identity, policy, jail descriptors and
  root-owned lock before serving a session. Only explicit authenticated
  mutation of that device's incoming files is permitted. Grants read-only.
- Separate trusted coordinator consumes existing scheduling/authorization
  and admission contracts (the existing three Artisan commands). Replace
  the DockerReader/docker-exec coupling by an explicitly authenticated,
  local in-stack bridge or colocated restricted CLI process. No Docker
  socket, no generic command runner, no public API. Scope and private proof
  format unchanged. Publisher retains separate non-root identity,
  protected keys and physical-file checks. Admission **is not SUCCESS**;
  only existing Horizon receipt acceptance can finalize.
- One named managed data volume by default; alternatively a Compose bind
  backed volume on an existing approved directory or existing named volume.
  Quarantine, protected state, pending publication and final publication
  stay on the same filesystem for required descriptor identity and
  atomic no-replace operations. Horizon sees only the publication subtree
  read-only (prefer volume subpath with prior initialization). Other roles,
  senders and network clients must not see publisher private keys or other
  device data. No arbitrary host directory auto-mounting.
- Explicit mounted-volume compatibility test (UID/permissions, descriptor
  identity across services, normal regular files, stable inode/dev identity,
  exclusive locks, atomic no-clobber rename, fsync, free space/inode
  accounting). No requirement for XFS or distinct disk; do not advertise
  arbitrary network/cloud filesystem semantics as supported. A backend
  which cannot honor those operations is reported incompatible, not accepted
  by silently weakening receipts.

## Portable bounded write foundation

The first component `tools/f02/portable/inbox.py` is dormant, tested on an
ordinary temporary directory with no XFS quota. It rejects growth before
mutation if per-file bytes, cumulative per-sender logical bytes or file
count would exceed the approved caps; counts empty files, bounds chunk
size, forbids sparse extension, subdirectories, traversal, special files,
symlinks and hardlinks. It takes the existing per-device session lock
exclusively for the full session; publisher's exclusive publication lock
therefore conflicts. Parallel requests within one session are serialized.
After an interrupted write it recounts actual size, never issues a receipt
or marks a backup successful. Explicit quarantine-only sender rename is
no-replace; explicit remove only concerns the sender's own incoming file,
never final copies, claims or grants.

The component is not a kernel quota: it enforces logical bytes/file count
only on writes mediated by the adapter. Free bytes/inodes reserve is a
best-effort headroom check, not a physical disk isolation guarantee against
other host workloads, filesystem allocation overhead or CoW. The adapter
must prevent direct filesystem access and preserve lock ownership for
the entire SSH session. Protocol handles must be bound to the exact
authorized name/inode: serialize requests, reject rename/remove or replacing
an open handle, sync before reporting close, enforce read/metadata limits
and refuse unsupported mutations (links, chmod expansion, chown, mkdir,
arbitrary setstat). No legacy sftp-server fallback in portable mode.

The second component (issue #426), `tools/f02/portable/session.py`, implements
the confined protocol-neutral session contract over this library. A production
caller must run with a non-root sender UID/GID and provide a protected
root-owned jail descriptor selected by the authenticated device binding (the
future transport must verify all ancestors and the sealed policy). The
virtual namespace is limited to /incoming and read-only /grants. An opaque
handle pins the physical inode; reads, writes, stats and close verify that
the authorized name still refers to that file. No replace, rename or removal
of an open file, arbitrary permission changes, sparse writes or unbounded
handles/chunks. Grants are regular root-owned, sender-group 0440 files with
bounded numeric names and sizes; disappearance or replacement invalidates
the handle. A failed write or sync cannot return a successful close. Incomplete
or interrupted data still needs the existing independent publisher checks
and receipt acceptance. Tests simulate device sessions on ordinary storage;
the production UID/ancestor binding, real SSH/SFTP transport and client
compatibility are separate required integration gates. This component
does not start a listener, issue grants or finalize backups.

The third component (issue #428) connects the session to real SFTP v3.
OpenSSH authenticates a dedicated **container-local** sender account with
a public key and executes only the forced subsystem. The fixed subsystem
selects a root-owned 0440 policy by actual non-root UID/GID, checks every
ancestor without following symlinks, validates the sealed device and limits,
and holds the existing shared publisher lock. Twisted Conch implements the
wire protocol; the adapter processes one bounded frame and one bounded reply
at a time, closes on malformed/unanswered requests, caps directory/file
handles and session lifetime, and advertises no alternate mutation extension.
Ordinary OpenSSH client delivery/get/rename/chmod is verified on synthetic
files; unsupported metadata, foreign grants, arbitrary paths and over-budget
writes are refused. No shell, native sftp-server fallback, Docker socket,
host account, host sshd configuration, disk formatting or systemd timer.

The candidate runtime image is a separate build target using a hash-locked
CPython 3.12 linux/amd64 wheel set (Twisted Conch 26.10.0 and dependencies);
it has no keys, active sender accounts or default publication ports. The CI
target adds synthetic-only tests and verifies the real SSH listener with
two in-container users, loopback, and Docker --network none. The local
OpenSSH client tests use direct subsystem mode, not public-key auth.
Dependency/license review, immutable image release packaging, root-sealed
account/host-key provisioning and rotation, full publisher/coordinator
integration, actual Compose deployment/limits and independent acceptance
remain required. This is not a standalone production installer or a
backup SUCCESS authority.

Before runtime activation, extend bounded accounting to publisher copies,
claims, run grants, protected metadata and temporary output. Approved
aggregate device budgets plus publication and metadata allowance must fit
the deployment's chosen logical budget; enforce hard limits on every
growth path and refuse at capacity without deleting historical evidence.
Budget publication separately from upload; prevent double reservation
and concurrent overcommit. Keep opt-in retention and tested recovery
separate. Filesystem reserve checks remain runtime diagnostics, not a
claim that unrelated applications cannot fill the host filesystem.
Benchmark scans and concurrent device traffic before declaring production
sizing. The optional XFS profile can still give kernel-enforced isolation.

## Portable coordinator and aggregate budget candidate (#430)

The coordinator is a separate, inactive candidate derived from the exact
application image (`tools/f02/portable/Coordinator.Dockerfile`). It calls only
the existing three F02 Artisan contracts through a fixed local CLI, as UID
1000:GID 33 with no added groups, input on stdin and bounded response, after
validating the read-only reader mount is the same directory inode as the
published subtree. It has no network command API or Docker socket. Existing
host-managed controller behavior is preserved; package-relative imports and
an optional inherited lock descriptor allow reuse of the grant/publisher
orchestration without changing the signed envelope, admission or receipt
semantics. The publisher runs as the distinct configured UID.

The root-sealed portable layout has `portable-ready-v1` (0400,
`portable-layout-validated\n`), `portable-publisher.lock` (0444 empty), and
`portable-enabled/<device>` (0400, `enabled-v1\n`) explicit approvals.
`automation.json`, `device-bindings.json` and per-UID binding records retain
their existing contracts. The new `portable-budget.json` (0600) contains
version 1, total/publication/metadata objects with integer bytes/files, and
reserve_bytes/reserve_inodes. All selected inbox caps plus separately
approved publication and metadata caps must fit the total. Fixed metadata
files, directories, lock/approval inodes, unused partial grant/claim/copy
records and final files are included; the isolated root-sealed per-UID
configuration directory is bounded by the device count and individual
record length, outside the managed-data allowance. Protected layout must
be initialized before activation; no arbitrary extra directories are
accepted. All managed data directories must share a filesystem.

Before grant creation and publication the coordinator recounts data and
tests prospective growth, including both protected grant copies and
completion manifest room. The global publication lock spans the check,
grant and publication, and is inherited by the publisher child (remains
held if the parent dies); SFTP still takes its independent per-device
session lock. Persisted claims recover the same inode without reserving
another publication copy. Grant eligibility is a headroom check, not an
exclusive future slot: actual publication is rechecked under the lock.
Independent sender writes remain bounded by sealed caps. Logical
accounting is not physical allocation enforcement; concurrent unrelated
filesystem writers can exhaust headroom. Unknown objects or exhausted
caps refuse growth; no automatic deletion. Scan sizing and filesystem
compatibility still need integrated acceptance.

The hosted disposable authenticated SFTP test additionally exercises
real grant issuance, incomplete and bad-digest refusal, successful signed
publication, a simulated lost admission response and same-inode retry,
global lock inheritance, revocation and budget exhaustion using a
**synthetic CLI contract**. This does not prove live Laravel admission
or receipt acceptance on the new profile. The separate coordinator image,
Compose init/profile, read-only subpath identity, UID provisioning,
native/local-presence/managed features and actual application/Horizon
recovery must still pass integrated deployment acceptance before enablement.

## First-run experience (required, not yet implemented)

The distribution entry point should be a simple documented
`docker compose up -d` with prebuilt reviewed local/registry image references
and private application configuration. The first-run wizard must be
reachable only via an explicitly selected safe bind/TLS policy; require
one-time authenticated setup, no well-known password or exposed admin
bootstrap. Do not show credentials in logs or Git.

Keep the wizard short:
1. Check actual deployment readiness (resource visibility, image/platform,
   chosen volumes' writable space/inodes and filesystem operations, ports,
   DB/Redis, bootstrap state). No host root privileges for discovery.
2. Recommend defaults for scheduler/worker concurrency and managed storage
   budget based on **container-visible** CPU/cgroup limits, memory limit
   and measured available bytes/inodes of target volumes. Ask anticipated
   number of devices, typical/largest backup and retention where not
   knowable; show why and allow overrides within validated constraints.
   Do not assume host total RAM, dedicated capacity or vendor formats.
   If quotas or cgroup data are unavailable, show uncertainty and propose
   conservative adjustable defaults, not automatic host changes.
3. Choose native backups, Local Presence and/or strict Managed SFTP;
   show the correct difference between presence and verified receipt.
   Offer named volume or approved existing bind directory through Compose;
   never offer automatic formatting. Configure explicit private ingress
   and HTTPS identity (operator supplies trusted certificate or approves
   temporary test certificate for a lab only).
4. Configure optional email/Telegram/WhatsApp credentials/recipient
   and templates; keep disabled until explicit approval and appropriate
   provider eligibility. Show review summary and apply once.
5. Show health, next configuration actions, credential rotation and
   recovery guidance. Wizard completion should be durable and resume-safe;
   subsequent starts must preserve settings, keys and data. Upgrades
   require explicit migration/backup and review.

Resource recommendations are estimates, not hardware guarantees. Use
read-only inspection inside containers; no host filesystem discovery via
Docker socket, no silent memory/disk limits or network changes.

## Acceptance and sequence

1. Bounded inbox library and unit tests (this issue). No live wiring.
2. Real bounded SFTP protocol adapter + closed in-stack coordinator bridge;
   verify authentication, lock, grants, normal sender workflow, wrong device,
   incomplete transfer, byte/inode exhaustion, partial writes, concurrent
   requests and publisher budget/ledger limits. No unmediated writer.
3. Compose init/runtime and concise first-run wizard with machine-aware
   recommendations; integrate all existing overlays and image packaging.
   Test one clean install without host accounts/disks/sshd/systemd changes,
   both named volume and existing bind directory, with all features enabled
   only as approved; no schema/history/replay regressions.
4. Repeat independent import and integrated acceptance on vm-rconfig-rc1
   using existing ordinary filesystem (do not format its unused disk).
   Native device backup, Local Presence, Managed positive/negative delivery,
   restart/receipt recovery, HTTPS, notifications/templates, backup/restore
   and orderly shutdown. Hosted tests are not independent acceptance.
5. Complete provider, licensing/dependency and release approval gates.
   Keep the prior local bundle as evidence, not the final distribution.

No change to the already accepted host-mode controller, publisher, Core
DB schema, scheduler, GUI or transport in this initial component slice.

## Single-command dormant first-install candidate

The initial portable deployment has one standalone `compose.portable.yaml`.
It is intentionally **loopback-only and laboratory-only** until the wizard,
trusted certificate provisioning, managed SFTP wiring, and other feature
profiles are finished and validated. It uses no host users, host systemd,
host SSH service, Docker socket, XFS or dedicated disk. No formatting.
It requires a Compose version supporting completed-service dependencies and
network gateway priority, a reviewed set of four locally available images
(app, DB, Redis, and Python coordinator derived from that exact app), and
working ordinary Docker volumes.

For a fresh disposable lab project only, select the reviewed references
through `RCONFIG_APP_IMAGE`, `RCONFIG_INIT_IMAGE`,
`RCONFIG_DB_IMAGE`, `RCONFIG_REDIS_IMAGE`; set
`RCONFIG_PORTABLE_LAB_APPROVAL=loopback-only-v1`, optionally
`RCONFIG_HTTPS_PORT` (default 18443, unprivileged ports only) and
`RCONFIG_TIMEZONE` (default UTC). Run:

```sh
docker compose -f compose.portable.yaml up -d --wait
```

The offline initializer is the only service with write access to the
separate credential volumes. It generates an APP_KEY, independent DB,
Redis and administrator credentials, and a per-install self-signed loopback
certificate. It seals a root-only manifest containing file identities by
content digest, config origin and timezone. An attempt fence is synced
before writing secrets; an incomplete, altered or inconsistent config
refuses without replacement. On recreation the initializer verifies the
seal and requires the completed storage marker and existing data volumes. An
interrupted first install requires explicit recovery, not an automatic retry.
The existing strict bootstrap creates the database and replaces the
Core default administrator; subsequent bootstrap starts verify the existing
completion marker, DB migration ledger, sealed admin and Redis identity,
without reseeding or migrating. Application, scheduler and Horizon receive
read-only configuration; only the app receives TLS keys, and no main role
receives the bootstrap administrator file. The legacy profile still uses
the original protected host file mounts. All optional custom runtime gates
remain closed in this candidate.

For an authorized local Docker operator in the lab, the first-run admin is
`rconfig-admin@example.invalid`. The unique password and certificate are
recoverable from the private volumes, not in logs or in Git:
`docker compose -f compose.portable.yaml run --rm --no-deps -T --entrypoint cat bootstrap /run/secrets/admin_password`
(only retrieve privately, never paste to chat or logs);
`docker compose -f compose.portable.yaml exec -T app cat /run/secrets/rconfig_https_chain`
for explicit trust/pinning. A browser on another machine may use a private
SSH tunnel to the loopback binding. Do not ignore certificate warnings for
a customer deployment. TLS rotation, one-time wizard authorization, and
non-loopback deployment require subsequent explicitly reviewed changes.

Do not remove volumes, modify the sealed configuration or regenerate
credentials in place. Backup and restore all state volumes together;
losing only some of them is not a supported reinstall/upgrade path.
The hosted test must verify authenticated HTTPS and complete container
recreation with the same secrets, DB ledger and admin hash. This does not
yet exercise portable Managed SFTP against live Laravel, alternative
storage, resource sizing, or notifications; the complete release is not
approved until these are integrated and independently accepted.

## Portable Managed offline layout provisioner (#434)

The candidate SFTP image includes `python3 -B -m portable.provision`.
This is an offline, root-only **container** initializer, not an installer
for the Docker host. It accepts a bounded JSON enrollment on stdin, version
1 with `budget` (the existing aggregate budget contract) and `devices`
(each exact device, rule, filename template, canonical comment-free
Ed25519 public key, and existing per-sender Limits). Duplicate devices,
rules, keys, unsupported templates, inconsistent caps or missing reserve
are refused. This is a fixed enrollment for the candidate; adding,
removing or rotating devices requires an explicit later lifecycle, not
re-running init with altered inputs.

Two distinct empty protected volume roots are required:
`/var/lib/rconfig-f02` (quarantine, grant and claim ledger, publisher
private key, published files and approvals) and `/run/rconfig-f02`
(transport host key, authorized sender keys, per-UID policy and seal).
Use new named volumes or purpose-created empty root-owned directories;
no formatting, host accounts, kernel quotas, privileged container or
host SSH changes. The initializer generates keys once and creates the
publisher and sender layout with numeric identities (publisher 60000,
senders 20000 onward assigned by sorted device ID); `accounts` creates
the corresponding identities in the disposable service container, not
on the host. It refuses collisions. The initializer has no listener
and never creates device approval markers.

`init` writes a durable attempt fence, then protected records and key
material; only after completion does it write a protected identity seal.
Repeated `init` with the exact canonical enrollment verifies rather
than overwrites. Changed enrollment, missing/modified keys or protected
records, changed layout permissions or an interrupted init fail closed.
Recovery requires an explicit operator decision, not automatic cleanup.
`verify` does the same read-only verification of the original layout.
`accounts` verifies the sealed transport configuration before creating
container-local identities. The actual publisher budget still verifies
the runtime inventory and locks; init does not certify backup contents.

Hosted disposable CI now builds the SFTP/managed layout using this same
initializer and verifies interruption refusal, stable key identity,
tamper/change refusal, no implicit approval, actual key authentication,
wrong-device rejection and signed-publication recovery with synthetic
Artisan. This does not yet provision the live Laravel environment, wire
the coordinator/reader mounts or enable the actual runtime. Compose
must still isolate the reader and transport mounts from publisher key
material and incorporate the enrollment into the authenticated wizard.

## Live Managed portable Compose candidate (#436)

The lab-only `compose.portable-managed.yaml` composes with the accepted
`compose.portable.yaml`. The dormant configuration, administrator seal,
database, Redis, TLS and application state remain intact. Provisioned storage
and transport volumes are separate, and a third named volume receives a
new root-sealed managed dotenv and approval derived from the exact dormant
configuration and the generated publisher public key. The HMAC key is
generated once, and repeated setup verifies existing bytes rather than
overwriting. Missing/partial/changed config is refused.

Current **disposable lab** transition after dormant first install:
supply explicit `RCONFIG_PORTABLE_MANAGED_APPROVAL=managed-loopback-v1`,
reviewed matching `RCONFIG_SFTP_IMAGE` (portable runtime target),
existing image variables and canonical enrollment JSON on stdin. With
`docker compose -f compose.portable.yaml -f compose.portable-managed.yaml`
as the prefix, run
`run --rm --no-deps -T managed-storage-init init < enrollment.json`, then
`run --rm --no-deps -T managed-config-init`. This is intentionally staged:
Docker volume subpaths must already exist before runtime container
creation. Then recreate the three application roles and start SFTP and
coordinator with `up -d --no-deps --force-recreate --wait app horizon scheduler sftp coordinator`.
Setup services are profiled and offline. The bootstrap retains the
original dormant config; initial deployment stays dormant by default.

SFTP binds only 127.0.0.1 (default 22222), with only the quarantine subpath
and protected read-only transport volume mounted. Horizon reads only the
published subpath, read-only. App/scheduler have no publication mount.
Coordinator receives the managed data, same publication subpath read-only
and only per-UID policy subpath (not SSH host key). It verifies the
publication inode and the publisher public key against the protected
managed dotenv before running the closed Artisan contracts as UID 1000:GID
33. The coordinator/SFTP roots are disposable writable container filesystems
to reconstruct local Unix identities; app/scheduler/Horizon remain
read-only containers. No Docker socket, host /etc, host account, systemd,
disk formatting or kernel quota requirement. All managed data remains on
one ordinary filesystem; logical quota limitations remain as documented.

The enrollment is fixed for this candidate and now persisted canonically
within the protected transport volume. An existing incomplete or older
candidate without this seal requires explicit review, not automatic
migration. Device approval is separately explicit via
`run --rm --no-deps -T managed-storage-init enable-device <device-id>`
(or `disable-device`); the same publication lock serializes changes.
Approval permits grant/publication reconciliation, not rule activation,
which must occur through the existing application lifecycle. Revoking
publication approval is not revocation of the authenticated SFTP account.

Hosted integration extends the already bootstrapped disposable stack:
create a synthetic device/rule dormant, derive config, authenticate using
the generated pinned host key, activate a one-time actual scheduler
occurrence, wait for the real grant, reject the incomplete payload,
upload the completion manifest, await actual Laravel/Horizon SUCCESS and
verify the single admission and receipt, then suspend the rule, revoke
device approval and recreate services without changing the SSH identity,
config, receipt or file inode. No direct run/admission/receipt insertion.
These are acceptance assertions awaiting hosted execution. The wizard,
additional feature modes, customer TLS selection, flexible storage
setup and independent VM validation still follow.


## Guided first-run commissioning plan (#438)

PR #437 has now passed the real disposable Laravel/Horizon Managed
integration (job 159534635659, `PORTABLE_MANAGED_INCOMPLETE_REFUSED=PASS`
and `PORTABLE_MANAGED_REAL_APP_RECEIPT_AND_RECREATE=PASS`). This confirms
the portable lab overlay, not a customer's storage or external traffic.

After the dormant install and administrator login, the dashboard link
or System Settings > Setup Wizard opens three steps: observe resources,
choose workload and backup modes/notification channels, review and
download a version-1 JSON commissioning plan. GET
`/api/settings/portable-setup` and POST
`/api/settings/portable-setup/plan` are authenticated, admin-only,
throttled, no-store. Only numeric observations from fixed proc/cgroup
files and the application storage filesystem are returned; no paths,
host inventory, secret values or external connections. A cgroup v2 limit
is used only when the process appears at the mounted namespace root;
missing/unsupported observations remain unknown. Parent limits and other
shared-host workloads may be invisible: these are observed ceilings, not
reserved capacity for the entire stack.

The operator estimates aggregate backups per device/day, device count,
average file size in KiB and desired history days. Initial storage advice
is twice the rounded payload estimate plus 5 GiB; not a hard quota,
database sizing guarantee or deletion policy. A small/medium/large
resource tier suggests a starting native worker count, never changes
Horizon. The observed application filesystem is compared with the
estimate, but the selected Managed/Presence/alternate directory requires
its own validation. Existing directory selection is an intent, not an
arbitrary path read or a claim that the bind mount is provisioned.
Selectable native, Local Presence, Managed SFTP and email/Telegram/
WhatsApp preserve independent semantics and provider approvals.

The JSON plan has `plan_only: true`, `applied: false`; it is not an
authorization, Compose overlay or executable configuration. No mutation
of rules, database, filesystem configuration, runtime gates, TLS, purge,
credentials or notifications. The subsequent commissioning bridge must
validate the plan and use restricted Compose/operator authority, without
giving the web application access to Docker's privileged socket.
Actual TLS selection, sender enrollment, bind storage validation,
notification secrets and deployment apply/recovery remain subsequent
release gates. Added focused PHP/API and Vue tests plus a real authenticated
HTTPS plan proof in the existing disposable first-install test, including
preservation of the sealed configuration and DB fingerprint. Hosted
execution is pending.


## Operator commissioning bridge — Managed profile (#440, accepted in #441)

The authenticated wizard was accepted in PR #439 (actual hosted HTTPS
plan export and Managed receipt/recreation). On the reviewed Docker host
the release operator can now check and apply that specific profile with
one CLI instead of separately invoking the volume setup and role startup:

```sh
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT \
  --plan commissioning-plan.json --enrollment enrollment.json --check
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT \
  --plan commissioning-plan.json --enrollment enrollment.json \
  --apply --approval managed-loopback-v1
```

Use the same reviewed local images, environment and release directory as
the already bootstrapped portable stack (including its original
`RCONFIG_PORTABLE_LAB_APPROVAL=loopback-only-v1`, HTTPS port/timezone and
the reviewed SFTP image). Enrollment is the existing validated public-key
policy shown above, with explicitly created inactive rule/device pairs.
The device count is an estimate; enrollment cannot exceed it.
The check is the default even when `--check` is omitted. It validates
bounded, unique-key JSON, the supported profile, the existing service
config hashes/image identities/health, project-owned ordinary volumes,
and the actual inactive rule/device pairs, with no pending F02 run.
It does not create containers/volumes or apply resource recommendations.
Do not run concurrent Compose or rule changes during commissioning.
The operator is already trusted with Docker; the web app receives no
Docker socket, host path or execution authority.

The initial accepted slice supports **named volume + Managed SFTP + no
notification channels**; the additive native profile candidate below
extends this without silently discarding desired modes. Approval still authorizes a loopback-only lab.
Apply delegates to the existing storage and config init, then starts the
five Managed runtime roles through Compose. It never recreates
DB/Redis/bootstrap/init, formats storage, adds host users, edits systemd,
activates a device/rule, purges files or sends notifications. Repeat with
the identical enrollment on an exactly healthy Managed project verifies
the sealed state without recreation. Rule activation and device
approval remain separate actions. The wizard recommendations are advice,
not physical quota guarantees or auto-retention. A failed initialization
or partial service transition is not silently reset: retain all volumes,
inspect the exact reviewed overlay and recover via the existing sealed
configuration/checkpoint process. Never use `down -v` as a repair on a
customer installation.

The hosted integration now obtains a second supported plan from the real
authenticated planner, checks non-mutating refusal of unsupported plan,
absent project and missing approval, invokes this CLI, verifies repeated
apply leaves container/volume identities unchanged, then exercises the
existing scheduler→SFTP→Horizon receipt and recreation checks. Local unit
tests use mocked Docker calls; PR #441 also passed actual hosted Compose
and real Managed receipt/recreation. The other portable modes, directory
option, real TLS, onboarding of senders and external provider acceptance
remain release gates.

## Native Core backups alongside Managed SFTP — candidate (#442)

Choose Native only, Managed SFTP only, or both in the authenticated
wizard, with ordinary named volumes and no notification channels for
this commissioning slice. Native-only requires no sender enrollment or
SFTP image. Apply only from the same reviewed release and existing
bootstrapped project. Before any profile transition, pause user tasks
and let native queues drain; do not dispatch work or run another Compose
command concurrently.

```sh
# Native-only wizard plan, no sender policy.
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT --plan native-plan.json --check
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT --plan native-plan.json \
  --apply --approval native-loopback-v1

# Native + Managed wizard plan, using the existing sealed enrollment.
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT --plan combined-plan.json \
  --enrollment enrollment.json --check
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT --plan combined-plan.json \
  --enrollment enrollment.json --apply --approval managed-native-loopback-v1
```

This opt-in overlay (`compose.portable-native.yaml`) adds only a routed
`device_egress` bridge with explicit gateway priority to Horizon. All
Horizon workers share the route; this is **not** per-device firewall
isolation. Access policy is the operator's network decision. No other
container joins that bridge, no new host ports are published, and ingress
is still loopback only. Native uses stock Core download jobs and ordinary
storage; no host accounts, filesystem format, device mount or systemd.
The managed profile retains its sealed configuration and read-only
publication subpath. Adding native to Managed recreates only Horizon;
adding Managed to native initializes the existing Managed volumes and
recreates/starts the five Managed roles. DB, Redis, bootstrap and init
retain their identities. Repeat of the same healthy profile has no
container recreation. Removal of a previously applied mode, unknown
runtime configuration or partial transitions are refused. Preserve the
selected overlays for all later Compose operations; never strip them
or delete volumes to recover.

CI must validate both normalized Compose combinations and unchanged
non-Horizon service hashes, real native-only commissioning and repeat,
then native+Managed commissioning, a real Core SSH job and exact,
unchanged Managed history and receipt. Local tests are not a substitute
for these hosted tests or independent deployment acceptance. Local
Presence, existing-directory storage, notification channel commissioning
and real TLS remain release work; no production authorization is implied.


## Local Presence on an existing directory — candidate (#444)

Local Presence can be selected alone (named volumes or existing directory)
or alongside Native and/or Managed SFTP (named volumes for application
and Managed data). In every Presence profile the administrator supplies
one existing canonical absolute folder on the local Linux Docker host.
The alias is `local_backups`, and each rule selects a relative directory
and filename pattern. The source must be readable/traversable by the
worker (1000:33); no installer chmod, chown, mkdir, disk formatting, or
host service installation is performed on that source. This does not
prove transfer completeness or generate an F02 verified receipt.
Do not select a system, application, secrets, or Docker data directory;
protect the source mount topology and ancestors. Nested mounts and
symlinked source roots are refused.

```sh
# Presence alone, using the wizard's exported plan.
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT --plan presence-plan.json \
  --presence-source /path/to/existing/backups --check
python3 -B docker/production/portable_commission.py \
  --project YOUR_EXISTING_PORTABLE_PROJECT --plan presence-plan.json \
  --presence-source /path/to/existing/backups \
  --apply --approval presence-loopback-v1
```

For Native+Presence use `native-presence-loopback-v1`; for Managed+Presence
use `managed-presence-loopback-v1`; for all three use
`managed-native-presence-loopback-v1`. Managed modes still require the
existing sealed enrollment. The source does not travel in the web plan
or reach the web/scheduler/SFTP/coordinator containers. Apply verifies
the directory identity from the unprivileged ephemeral probe against
the local Linux Docker host before writing the separate approval
volume, and verifies the live worker sees the same identity. Subsequent
Compose operations must preserve `compose.portable-presence.yaml`,
`RCONFIG_PRESENCE_SOURCE` and
`RCONFIG_PORTABLE_PRESENCE_APPROVAL=presence-loopback-v1`, along with any
previous overlays. No implicit activation or deletion; repeated apply
verifies the existing seal and leaves unrelated containers unchanged.
Do not reconfigure while user jobs or rules are active.

This is read-only metadata observation, not general acceptance of
arbitrary writable bind-backed application or Managed storage.
CI checks actual authenticated wizard export, Presence-only and all
three runtime profiles, manual/scheduled present and scheduled absent,
same source ownership/hash/inode, and unchanged Native and Managed
ledgers. Hosted CI and independent release acceptance remain necessary.

## Portable notification commissioning (candidate #446)

Once **all selected backup modes** have been commissioned from an authenticated
wizard plan with notifications disabled, export a new plan for the same modes
with the desired channels. The same existing provider adapters and template
editor are retained; this stage does not activate backup rules, change device
approvals or send a test message. The operator must supply valid provider
settings and obtain any required provider approval independently.

Use an owner-only regular JSON file (mode 0600, not a symlink, outside source
control). Its exact top-level shape is `{"version":1,"settings":{...}}`;
section/field names match the legacy production notification profile
(`custom-backup-notifications`, `rconfig-native-backup-notifications`,
`rconfig-backup-email`, `rconfig-telegram`, `rconfig-whatsapp`).
For each selected source, supply a prospective UTC floor (YYYY-MM-DD HH:MM:SS)
and explicitly choose Presence outcomes per enabled channel where applicable.
No stale floor is accepted when initially sealing a profile. No provider
credentials are passed on a command line, interpolated into Compose or stored
in the downloadable nonsecret wizard plan.

Use the reviewed local images and project already commissioned by the earlier
operator CLI. For a profile including Local Presence, supply the identical
existing read-only source via `--presence-source`; omit this argument otherwise.

```sh
python3 -B docker/production/portable_notify.py --project PROJECT \
  --plan PLAN.json --profile PRIVATE.json --check
python3 -B docker/production/portable_notify.py --project PROJECT \
  --plan PLAN.json --profile PRIVATE.json --apply \
  --approval notifications-loopback-v1
```

Check validates the current healthy, quiescent runtime and profile shape without
writing. Apply seals the configuration to the exact selected dotenv in a
root-owned ordinary named volume using a networkless one-shot initializer,
runs existing PHP adapter preparation without sending messages, then recreates
only app, Horizon and scheduler. Repeating apply with identical settings checks
the existing seal and preserves container identities. Partial or changed seals
refuse automatic overwrite. Stop concurrent user operations during commissioning.

For subsequent Compose operations include `compose.portable-notifications.yaml`
after the selected backup overlays; set
`RCONFIG_PORTABLE_NOTIFICATION_APPROVAL=notifications-loopback-v1` and
`RCONFIG_PORTABLE_NOTIFICATION_ENV_VOLUME=managed_config` when Managed is selected
(or `app_config` otherwise). These variables are nonsecret. The profile volume
is read-only to each application role, and only Horizon joins the dedicated
routed device/provider bridge. No new published port or host storage change.
Do not start the initializer without the exact reviewed profile.

This is still a candidate, not external provider acceptance. CI checks
prospective exclusion and a real worker using a deliberately closed loopback
SMTP endpoint (uncertain delivery, never success); it does not assert delivery
to an external provider.

### Rotate or revoke an existing provider profile (#479)

Use the same deployed project, exact images, Compose selections, storage and
approved presence source. Keep a private 0600 copy of the exact **current**
provider JSON and a separate 0600 replacement. Use a wizard plan with the
same backup modes and storage but the desired remaining notification channels.
For each remaining source (and WhatsApp, if selected), choose a **new future
UTC floor**. This deliberately excludes events before the cutover even when
only credentials change; it never replays old outcomes under a new recipient.
Remove the settings and event selections for revoked channels. To revoke
every channel, select no notification channels and use the exact JSON
`{"version":1,"settings":{}}`. The notification overlay remains installed,
with all automatic delivery gates closed and no notification supervisor.

With an exclusive maintenance window, pause user backup schedules and
external rules; stop concurrent UI/API/manual dispatch and other Docker
administration. Wait for all queues (including delayed/reserved work) and
delivery attempts to drain. The operator must review unresolved `sending`
rows separately; maintenance never resets them or retries failed jobs.
Keep both profiles private, and take the normal protected recovery checkpoint
before changes. Do not retry historical notification jobs against a new
recipient.

```sh
python3 -B docker/production/portable_notification_maintain.py --project PROJECT \
  --plan PLAN.json --current-profile CURRENT.json --profile NEXT.json --check
python3 -B docker/production/portable_notification_maintain.py --project PROJECT \
  --plan PLAN.json --current-profile CURRENT.json --profile NEXT.json --apply \
  --approval notifications-maintenance-v1
```

Include the same `--presence-source`, `--app-storage`, `--managed-storage`
arguments where applicable. Check uses a temporary networkless seal verifier
and prepares provider adapters in memory without sending or changing the
persisted profile, containers, rules or data. No provider credentials are
printed. Apply stops app and scheduler, then Horizon; checks all queues and
the delivery ledger again in a temporary PHP process; and replaces the pair
against the exact prior seal. A protected transaction marker and staged
writes are synced before publication. Extra files or a mismatched seal prevent
normal application startup. The same three original containers restart only
after adapter and runtime preflight. Redis, DB, SFTP, coordinator, storage,
TLS and histories are not recreated. An identical healthy repeat is a no-op.

If interrupted, preserve the two private input profiles and volumes. Do not
remove the marker, clear queues, delete containers or start roles manually.
After verifying the same project/inputs, ensure app, scheduler and Horizon
are cleanly stopped (the other services remain running), then repeat the same
check/apply. The exact journal and current/replacement identities are required
to finish an interrupted pair. If a partial stop or failed restart leaves a
mix of running/stopped roles, first stop only those three roles gracefully
using the same Compose overlays. If the seal is complete but the new profile
fails runtime preflight, correct the replacement and use the now-sealed
profile as the current input; choose fresh future floors. Retain the protected
pre-maintenance checkpoint for exact rollback in an isolated recovery
environment. Do not force a stale floor or replay uncertain outcomes.

This path does not change backup modes or replace the separate external
provider acceptance gate. No credential provisioning, storage formatting,
Docker socket in the application, or additional host service is required.

## Optional existing-directory writable storage (candidate #448)

Ordinary Docker-managed named volumes remain the default. For local Linux
Docker with POSIX ownership and standard bind-mount semantics, the operator
may independently select two existing dedicated directories:

- Core application storage (including native configuration backup files):
  `compose.portable-app-storage.yaml`, `RCONFIG_PORTABLE_APP_STORAGE`.
- Managed SFTP data (quarantine, protected state, published backups on the
  same filesystem): `compose.portable-managed-storage.yaml`,
  `RCONFIG_PORTABLE_MANAGED_STORAGE`.

These overlays use Docker's documented named local-driver bind pattern
(`type: none`, `o: bind`, `device: <absolute-existing-directory>`), preserving
volume names, subpath mounts, service permissions, and container roles.
See <https://docs.docker.com/reference/compose-file/volumes/#driver_opts> and
<https://docs.docker.com/engine/storage/volumes/#mount-a-volume-subdirectory>.
DB, Redis, TLS/secret and Managed transport volumes remain ordinary named
volumes; Local Presence retains its distinct read-only source. No disk
creation, filesystem formatting, dedicated partition, host user, systemd,
or mandatory host path. Filesystems with unsupported ownership, links,
locking or atomic publication semantics must fail the existing runtime
checks rather than weaken them (network shares are not certified here).

Choose initially **empty, dedicated root:root 0755 directories** before a
fresh install (or choose the default named volumes and omit every storage
option). This is an optional placement choice, not a request to change
permissions of an existing shared directory. Do not select a directory
already used by another application, an ancestor of another volume, a
symlink, a source containing nested mounts, a protected system directory,
or a Local Presence source. No automatic data migration or in-place remap.
Do not point a fresh project at a previously populated backup directory.

Using the reviewed local images and nonsecret Compose variables documented
above, run the **read-only** check:

```sh
python3 -B docker/production/portable_storage.py --project PROJECT \
  --app-storage /approved/empty-app-data \
  --managed-storage /approved/empty-managed-data --check
```

Omit either argument to retain the ordinary named volume for that data
class. The check reports available bytes/inodes for each directory, not
dedicated capacity or quotas (values on shared filesystems are not
additive). Use the same reviewed paths for the subsequent Compose
operations. For initial Core app deployment, set the selected application
storage variable and include its overlay alongside the base:
```sh
export RCONFIG_PORTABLE_APP_STORAGE=/approved/empty-app-data
docker compose --env-file /dev/null -p PROJECT \
  -f compose.portable.yaml -f compose.portable-app-storage.yaml \
  up -d --wait --wait-timeout 300
```
If only Managed placement is selected, omit the Core overlay during base
bootstrap. Export an authenticated wizard plan with "existing directory"
when using a writable bind-backed volume (Presence-only read-only directory
plans retain their previous semantics); pass the same `--app-storage`
and/or `--managed-storage` directly to the applicable commissioning CLI.
Managed storage is attached only at initial Managed commissioning. For
subsequent operations include the selected storage overlay(s) and nonsecret
variables consistently; the CLI adds them based on explicit arguments and
ignores ambient storage variables. The notification commissioning CLI
accepts those same arguments.

The CLI checks local Docker context, exact inspect-time driver options and
project ownership, absence of overlapping foreign Docker mounts, and host/
container inode identity for Core, Managed root, published and quarantine
subpaths. It refuses to attach a nonempty uninitialized directory, a
changed binding or inconsistent state. This is placement for fresh
deployments, not a migration utility. An operator must stop and diagnose
a refused or partial deployment; never remove a populated volume to
resolve a mismatch. Back up the selected directory trees and all other
project data/secret volumes together. Do not infer safety of `down -v`
for application state from the host bind's independent lifetime.

Hosted CI exercises both placements end-to-end on disposable synthetic
fixtures, including retained host files after Docker volume references
are removed. This candidate does not change the existing production
release gate, nor certify other engines, remote Docker, or storage drivers.

## Optional trusted HTTPS first-install profile (#450)

The base Compose file remains loopback-only with a generated laboratory
certificate. For a fresh install an operator may instead approve an explicit
direct TLS endpoint. No certificate acquisition, automatic network exposure,
host firewall change or trust-store modification is performed. Prepare a
dedicated canonical directory (not a system certificate store, release
directory, storage or Presence source) containing **only** these files:

| File | Ownership and mode | Contents |
| --- | --- | --- |
| `fullchain.pem` | root:root 0444 | PEM server certificate first, then intermediates if needed |
| `privkey.pem` | root:root 0400 | Matching unencrypted PEM private key |
| `ca.pem` | root:root 0444 | Operator-reviewed PEM CA trust anchor(s) |

The directory must be root:root 0700. Use the same reviewed local images as
the base installation and explicitly select the origin, published IPv4
interface and port (the origin port must match, defaulting to 443 when
omitted). For example, with documentation-only addresses:

```sh
export RCONFIG_PORTABLE_LAB_APPROVAL=trusted-tls-v1
export RCONFIG_PORTABLE_TLS_SOURCE=/approved/rconfig-tls
export RCONFIG_PORTABLE_TLS_ORIGIN=https://rconfig.example.invalid
export RCONFIG_HTTPS_BIND_IP=192.0.2.23
export RCONFIG_HTTPS_PORT=443
docker compose --env-file /dev/null -p PROJECT \
  -f compose.portable.yaml -f compose.portable-trusted-tls.yaml config --quiet
docker compose --env-file /dev/null -p PROJECT \
  -f compose.portable.yaml -f compose.portable-trusted-tls.yaml \
  up -d --wait --wait-timeout 300
```

Replace the example origin and IP with the authorized values for the target
host. Use a Compose version supporting the existing deployment features and
`!override` (which replaces the original published port rather than adding
a second port). Include the same overlay and exact variables on all later
Compose operations, together with the selected storage/profile overlays.
The storage, commissioning and notification CLIs select the trusted TLS
overlay from these explicit environment settings, including their read-only
Compose and identity checks. Their existing commissioning approvals still
apply; the TLS selection does not authorize any backup or notification.

The networkless initializer verifies the exact certificate/key/CA bytes
offline (server purpose, dates, DNS/IP SAN, matching key, explicit CA trust
without ambient CA paths). It rejects symlinks, hardlinks, incorrect ownership,
oversized or extra input, an untrusted/self-signed leaf and wildcard **bind
addresses**. Only the serving chain and private key are copied into the existing
protected TLS volume; only Apache consumes that volume. The supplied CA is
not installed in the container or host trust store. Clients must independently
trust the issuing CA. TLS profile, bind and input digests are part of the
first-install seal; a changed input on ordinary reinitialization refuses
rather than overwriting secrets. Existing self-signed deployments are not
converted. For an existing trusted installation, use the explicit offline
renewal below. Native, Presence and notifications retain their existing profiles.
No production authorization is implied. Hosted CI must prove actual Compose
port replacement, certificate refusal and authenticated HTTPS with a
disposable CA (the second, bind-backed install reuses the full mode tests).

## Optional Managed SFTP network endpoint (#452)

The default Managed SFTP profile remains bound to loopback. For a fresh
Managed commissioning on an authorized network, choose an explicit host
IPv4 address (non-loopback, non-wildcard, unicast) and TCP port. Neither
HTTPS nor SFTP depends on a dedicated disk, host SSH account, host sshd,
host timer, or a particular host addressing scheme. In addition to the
existing reviewed variables and profile approvals, explicitly set:

```sh
export RCONFIG_PORTABLE_MANAGED_INGRESS_APPROVAL=network-ingress-v1
export RCONFIG_SFTP_BIND_IP=192.0.2.23
export RCONFIG_SFTP_PORT=22222
```

These are example-only values; choose an existing address and unused port
on the authorized Docker host. Use the same previously documented
commissioning CLI and selected storage/profile arguments; it automatically
adds `compose.portable-managed-ingress.yaml` **after**
`compose.portable-managed.yaml` when Managed mode is selected. If using
Compose directly, include both overlays in that order, plus the same
base/TLS/storage/native/Presence/notification overlays already selected.
The replacement port maps exactly the selected address/port to container
TCP 2222, removing the default loopback publication, not adding another.
The SFTP service checks the explicit approval, address and port before
starting its existing key-only SSH daemon. The commissioning CLI checks
the normalized and actual Docker port binding, including on repeat; a
changed configuration is refused, not automatically rebound. TLS and
SFTP addresses can be selected independently; an identical address/port
pair is refused.

Obtain the protected SFTP host public key from the existing documented
Managed transport volume and distribute its verified fingerprint to the
approved sender(s). Keep the existing per-device enrollment, grants,
completion manifest, quarantine and receipt workflow unchanged. Starting
the listener does not enable rules or device publication approvals.

Binding a particular host IP is **not** a source-IP ACL or firewall policy:
Docker routing may still permit access via other interfaces to that IP.
Place the address on the approved network and enforce the permitted
sources with the site's network/firewall policy; see
[Docker port publishing and mapping](https://docs.docker.com/engine/network/port-publishing/).
No changes to the host firewall or public exposure are automated. Existing
Managed deployments must not be silently reconfigured; any endpoint
migration needs a separately reviewed cutover. Hosted disposable acceptance
uses the existing project bridge gateway and an independent synthetic
SFTP client (never the public host address), strict host-key verification,
wrong-key/wildcard/refused-rebind checks, a complete real backup receipt,
recreation and all four selected feature groups.


## Explicit offline trusted HTTPS renewal (#454)

The trusted profile supports replacement of the serving certificate and key
without reseeding credentials or reinstalling the stack. The origin, timezone,
bind address, port, Compose project, image and all storage/profile selections
must remain unchanged. No ACME client, automatic certificate acquisition, global
CA installation, hostname migration or lab-to-trusted conversion is included.
The new certificate must be currently valid for the existing origin and match
the supplied key and approved CA. An expired *old* certificate does not prevent
this workflow, provided the existing seal and data are intact.

Use the reviewed local Compose configuration and images containing the renewal
implementation. Take a consistent checkpoint of the installed state, secrets
(including TLS and initializer state), data volumes and previous private
certificate material before starting. Use the same private source directory
and replace its three input files with the reviewed new material, preserving
the exact permissions documented above. Do not mix in extra files; never
publish the input or checkpoint. Change client trust independently if the CA
changes.

Below, `dc` denotes the operator's **existing** Docker Compose command with the
exact project name, env-file and complete selected overlay list, not a second
installation. First run the read-only configuration and renewal checks:

```sh
dc config --quiet
dc run --rm --no-deps -T init --check-tls-rotation
```

`READY` means the input is valid and a change is needed; `RESUME` indicates an
interrupted journal; `EXISTING` means the canonical TLS material is unchanged.
Every refusal must be investigated without deleting any volumes. The check
does not modify the installed data or prove that the serving app is stopped.

Plan a short HTTPS maintenance window. Capture the original app container
identity and stop only the app (do not use `down`, remove volumes, or start a
second project). Confirm it exited cleanly and that no running container
consumes the project's TLS volume. Stop concurrent Compose operations and
ensure exclusive operator access to this project throughout maintenance.
For example, in the same shell after defining `dc`:

```sh
app_id="$(dc ps -q app)"
test -n "$app_id"
tls_volume="$(docker inspect --format '{{range .Mounts}}{{if and (eq .Type "volume") (eq .Destination "/run/secrets")}}{{.Name}}{{end}}{{end}}' "$app_id")"
```

Use the TLS volume name from the actual app mount in `docker inspect` (see
`tls_auth` in the Compose configuration); verify that it is the reviewed
project volume. Then stop the app and confirm that the selected TLS volume has
no running consumers. If resuming after a failed attempt, identify the
original stopped app with `dc ps -aq app`.

```sh
dc stop -t 120 app
test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}}' "$app_id")" = 'exited 0'
test -n "$tls_volume"
test -z "$(docker ps -q --filter "volume=$tls_volume")"
```

Only after those checks pass, apply and verify the updated seal:

```sh
dc run --rm --no-deps -T -e RCONFIG_PORTABLE_TLS_ROTATION_APPROVAL=offline-rotate-v1 init --rotate-tls
dc run --rm --no-deps -T init
dc up -d --no-deps --wait --wait-timeout 180 app
```

Expected results are `PORTABLE_TLS_ROTATION=ROTATED` (or `EXISTING` for a repeat)
and `PORTABLE_INIT=EXISTING`. Confirm the exact original app container is
healthy, the other roles were not restarted, and HTTPS presents the newly
approved certificate with client-side trust and hostname verification. Verify
authenticated access. Do not restart the app if any rotation or seal check
refuses.

The networkless initializer holds its existing exclusive lock; a durable
journal records the old and new **digests**, not private key contents. Each
serving file is replaced via a same-directory atomic rename and the seal is
updated last. Ordinary initialization refuses an in-progress transaction. If
interrupted, keep the app stopped and the identical reviewed input, repeat
the check and explicitly approved apply. Unrelated credential drift, changed
endpoint, wrong input or unexpected files refuse. A corrupt journal or missing
data requires reviewed checkpoint recovery, not manual seal editing.
The offline stop and consumer checks are operator responsibilities (the
initializer deliberately has no Docker socket or host access). No change is
authorized to a customer deployment by this candidate.

## Unified first-run handoff (#456)

After the initial portable Compose bootstrap, log in with the generated
administrator credential and open **Setup Wizard**. The first page reports
container-visible resources, the second collects expected workload, storage
preference, backup modes and desired notification channels, and the final page
recommends initial capacity and worker sizing. Download **one** JSON plan
containing the entire selection. No provider credential or private key belongs
in this plan, in browser storage, or in a Compose environment variable.

Use the same reviewed local images, TLS settings, project and storage selections
as the original installation. Prepare only inputs applicable to the selection:
an enrollment of explicitly suspended Managed rules, device IDs, public sender
keys and reviewed write budgets; an approved existing read-only directory for
Local Presence; and, if channels were selected, an owner-only provider JSON
profile (0600) with a future UTC floor and the appropriate provider approvals.
The individual profile sections above describe their exact schemas and
permissions. No input is needed for native-only backups. A new customer
installation can use ordinary Docker named volumes without a dedicated disk,
mkfs, host accounts, sshd or systemd.

The wizard shows two conditional commands for its exact selections, with
copy buttons. Each includes the identical reviewed nonsecret JSON plan as an
inline `--plan-b64=...` argument, so downloading or transferring a plan file
is no longer required. Copy the check command, replace the project and any
applicable local path placeholders, and run it from the reviewed release
directory on the Docker host with Python 3 and the existing Docker Compose
CLI. Only after a successful check, copy the apply command and use the same
project, paths and reviewed environment. Base64 is transport encoding, not
encryption or authorization: keep credentials, provider profiles, sender
private keys and real backup contents out of the plan and shell commands.
The operator CLI validates the decoded plan with the same strict schema
and bounded input size as a file, before any Docker action.

The JSON download is still available for review or offline file-based
workflows. The original `--plan` file option remains supported and is
mutually exclusive with `--plan-b64`. For a native-only downloaded plan:

```sh
python3 -B docker/production/portable_setup.py --project PROJECT \
  --plan rconfig-commissioning-plan.json --check
python3 -B docker/production/portable_setup.py --project PROJECT \
  --plan rconfig-commissioning-plan.json --apply --approval portable-setup-v1
```

For all backup modes and desired notification channels, the same plan is used
for both stages (substitute reviewed local paths):

```sh
python3 -B docker/production/portable_setup.py --project PROJECT \
  --plan rconfig-commissioning-plan.json --enrollment /approved/enrollment.json \
  --presence-source /approved/backups --profile /approved/providers.json --check
python3 -B docker/production/portable_setup.py --project PROJECT \
  --plan rconfig-commissioning-plan.json --enrollment /approved/enrollment.json \
  --presence-source /approved/backups --profile /approved/providers.json \
  --apply --approval portable-setup-v1
```

Include the exact `--app-storage` and/or `--managed-storage` directory arguments
when the reviewed plan selects these existing-directory volumes. Core application
storage was selected before initial bootstrap; Managed storage is selected before
its first provisioning. Existing storage cannot be silently relocated.
For trusted TLS or a Managed network endpoint retain their explicitly reviewed
environment variables and local image references. For maintenance, continue
using the full selected overlay list as described above.

The read-only check validates the plan schema, all local input shapes, provider
selection and prospective floor, both desired Compose contracts and image
identities, volumes/networks, and the current additive backup runtime. On an
already-notified project it requires the exact complete configuration and
checks the existing canonical enrollment and provider digests without printing
either settings file. A successful check is not proof of provider connectivity,
write capacity, or a delivered message; the runtime-specific provider preparation
can only follow healthy backup commissioning.

Apply explicitly commissions the selected backup modes, verifies their healthy
sealed runtime, and then configures the selected notification channels with the
existing networkless sealer and provider preflight. Existing seals are validated
on repeat and healthy runtime identities are preserved. No backup rule, device
approval, retention deletion, historical notification replay, or test send is
authorized by this command. Return to the wizard to refresh the resource and
runtime observations; activation of individual backups and provider acceptance
remain separate operator actions.

If interrupted after healthy backup commissioning but before notification
commissioning, keep the same project and storage selections and repeat the same
plan. If a not-yet-sealed prospective floor has expired, review a new future
floor; the command never adjusts it automatically. A partial runtime transition,
changed or partial seal, expired floor on unfinished sealed setup, or inconsistent
existing data refuses instead of deleting volumes or rolling back automatically.
Preserve the project and investigate or use a reviewed checkpoint recovery.
No Docker SDK or socket is added to the web application. There are no new host
services, privileges or filesystem changes beyond the existing reviewed Compose
provisioning. The previous individual commissioning CLIs remain available.

## Offline portable deployment bundle v2 (#458)

The older three-image candidate bundle remains valid for the legacy profiles,
but is not sufficient for portable Compose. The optional paired
`--init-id` and `--sftp-id` export arguments produce a version-2
`portable-release-candidate` with all five linux/amd64 image IDs:
application, MariaDB, Redis, matching coordinator and portable SFTP.
The application and SFTP build labels must match the exact approved Git
revision; the coordinator inherits that revision from the application and
must also declare its exact application image ID and contain its filesystem
layers as a strict prefix. Labels and local IDs are consistency checks,
not substitutes for a trusted build and authenticated checksum fingerprint.
The candidate contains the complete archived Git source (including its
license, Dockerfiles and all portable Compose overlays), no installed state
or credentials, and five immutable local Compose aliases in `images.env`.

An authorized release-builder can reuse the existing application build
with `SOURCE_REVISION` equal to the clean worktree HEAD. Build the matching
coordinator using the exact reviewed application reference and the
`RCONFIG_APP_BASE_ID` build argument equal to its inspected image ID; build
the SFTP runtime target with the same `SOURCE_REVISION`. Pass all five
inspected image IDs to `docker/production/bundle.py export --source ...
--revision ... --bundle ... --app-id ... --db-id ... --redis-id ...
--init-id ... --sftp-id ...`. Do not reuse a candidate directory or retag an
unverified image. Authenticate the printed SHA256 of SHA256SUMS separately
from the bundle transfer.

### Test VM handoff (offline, no local image builds)

After transferring the candidate directory, on a compatible Linux amd64
Docker/Compose host with Python 3.12+:

1. Verify the SHA256 of `SHA256SUMS` against the authenticated value supplied
   separately by the release operator, then run `sha256sum -c SHA256SUMS`
   in the bundle directory **before executing its helper**. Keep the
   directory private and under the operator's control.
2. With the verified bundle directory as the current directory and SUMS_SHA
   set to that reviewed 64-hex fingerprint:

   ```sh
   python3 -B bundle.py load --bundle . --expected-sums-sha256 "$SUMS_SHA"
   python3 -B bundle.py prepare --bundle . --expected-sums-sha256 "$SUMS_SHA" \
     --destination /approved/new-rconfig-deployment
   ```

   The second command rechecks local image identities and extracts the
   verified source into an exclusively new directory. It rejects links,
   path escape, duplicate members, nonregular files, reserved image-env
   collisions, or an existing destination. No volumes, containers,
   listeners, credentials, partitions or host services are created by
   either command. On a partial preparation, review rather than overwrite
   the destination. The old bundle remains usable with verify/load/check-local
   but cannot prepare the portable deployment.
3. From the prepared directory, load the five verified local references
   into the operator environment (also used by the later commissioning CLI)
   and start the default dormant Compose profile:

   ```sh
   set -a
   . ./images.env
   set +a
   export RCONFIG_PORTABLE_LAB_APPROVAL=loopback-only-v1
   docker compose --env-file /dev/null -p PROJECT -f compose.portable.yaml up -d --wait --wait-timeout 300
   ```

   Replace PROJECT with a new reviewed project name. For a direct trusted
   endpoint or an existing-directory application volume, review the
   corresponding selection and include its overlay from the first start,
   as documented above. Do not silently convert an existing deployment.
4. Sign in with the generated administrator credential (privately retrieve
   it as described in the first-install section); follow the authenticated
   setup wizard and its single check/apply handoff. Keep the same Compose
   project, image references, TLS and storage selections on subsequent
   operations. Select channels and device approvals explicitly; none are
   enabled by loading the bundle.

Hosted CI exports a clean worktree at the exact built revision, removes
only the newly created bundle aliases, imports them back, prepares a new
directory and verifies that the import/preparation did not change container
inventory. The existing named-volume and bind-backed/trusted-TLS end-to-end
suites then use that extracted directory and the five offline aliases.
No registry publication, tag, independent VM acceptance, provider send or
general production approval is implied.
