# Managed delivery publisher (release candidate, not deployed)

Linux-only, local operator-controlled component. No listener, database credentials, network calls or automatic installation. Use a dedicated **non-root** publisher UID, separate uploader UID for each device, and a read-only reader identity. This is only for managed senders that explicitly attest successful completion; ordinary push-only equipment uses Local Presence. A manifest is a sender assertion, not proof the device regenerated its configuration.

## Protected layout and contract

The trusted orchestrator selects an absolute publisher root, with every ancestor owned by root or the publisher and not group/world writable. Do not locate this root below a writable temporary directory. The caller supplies only the root and positive run ID; no sender controls either. Under the root:

| Path | Owner and mode |
|---|---|
| `grants/` | root, no group/other write, publisher can traverse |
| `grants/<run>.json` | root:publisher-readable group, 0440, immutable once issued |
| `claims/` | publisher, 0700, durable |
| `quarantine/<device>/` | protected root/publisher, no group/other write |
| `quarantine/<device>/session.lock` | root, no group/other write, both roles can open read-only |
| `quarantine/<device>/incoming/` | device uploader, no group/other write, publisher can read/traverse |
| `published/<device>/` | publisher:reader group, 0750 |
| `published/.private-<device>/` | publisher, 0700, same filesystem as final directory |
| `publisher.pem` | publisher, 0600, Ed25519 PEM private key |

The uploader must be isolated from the protected ancestors, grants, key, claims, published/private directories and every other device. Every writer session must hold a flock on the **same root-owned lock inode** before accessing the incoming directory and until all writer descriptors are closed. The supported managed SFTP profile takes an exclusive lock to serialize sender sessions. The publisher holds the exclusive lock through copying, durable claim, rename and signature. Merely configuring SFTP/FTP/FTPS does not satisfy this contract. No unapproved protocol wrapper is installed by this PR. Use local Linux filesystem with reliable flock, fsync, renameat2(RENAME_NOREPLACE), memfd and matching inode/device metadata in the reader mount. No NFS or cross-filesystem fallback. Run under a bounded external process timeout.

A separate trusted grant authority must authorize the actual pending rConfig occurrence and sender, issue one unpredictable 128-bit nonce per run, persist the grant immutably, and deliver that nonce to the authenticated sender. The publisher does **not** create grants. The local authorization and grant store described below are implemented; their actual trusted-controller integration is still required. Grant is strict JSON object with exactly:

```json
{"version":1,"run":123,"rule":456,"device":789,"start":1796288400,"deadline":1796288700,"nonce":"<32 lowercase hex>","filename":"backup-unique.cfg","uploader_uid":2001,"reader_gid":2004,"max_bytes":104857600}
```

All example IDs/times are synthetic. Grant must be root-owned 0440; `start` inclusive and `deadline` exclusive in UTC epoch seconds. Sender uploads the exact granted basename and writes `backup.ready.json` last, with version 1, device, nonce, filename, size and sha256 (strict object, no duplicate keys). A successful copy is hashed, compared to the manifest, synced and frozen as a private reader-only inode; consume the grant by exclusive durable nonce claim before an atomic no-overwrite rename. Reopen/hash the actual final descriptor; sign only the final metadata. Repeated invocation within the original window reconciles only the bound inode, never reads a new upload or overwrites a final file. Orphan private data before a durable claim, partial claims, conflicting inode, expired grant or replacement fail closed; explicit operator reconciliation is required. Do not remove claims or reuse grants; retention/restore policy must preserve their identity. Use unique filenames per occurrence or separately approved retention after receipt.

Invoke only from an authorized local orchestrator, with pipefail and a timeout on both sides, passing stdout directly to the existing reader-side `rconfig:f02-admit-publication` stdin; never capture the envelope in ordinary logs or argv. The reader receives only the corresponding Ed25519 public key. Publisher stdout is a signed private proof, not SUCCESS. SQL admission and later worker verification remain independent. OpenSSL executable at /usr/bin/openssl and Python 3 on Linux required; no new PHP packages. Keep the signer separate from the uploader and app. The reader mount must be read-only and expose the same final descriptor identity.

## Local grant authority (candidate)

The trusted local controller obtains the authenticated sender's numeric UID and corresponding rConfig device ID from its approved identity mapping, not from an upload or untrusted request body. It invokes `rconfig:f02-authorize-grant` in the rConfig runtime with a bounded closed stdin pipe carrying JSON `[1,run,device,filename]` plus newline. Laravel checks the actual SQL pending occurrence under a row lock, active rule/task and exact device linkage, filename pattern, original UTC window, configured limits, five gates and public key, and absence of admission/receipt. It returns only a scope object (version, run, rule, device, start, deadline, filename, max_bytes), not a nonce or SUCCESS. This is read-only and does not reserve a backup slot.

The approved controller checks the exit code and passes only that private stdout, without alteration, to `issue_grant.py <protected-root> <authenticated-uid>` on a closed stdin pipe. Install the issuer, its imported publisher module and their ancestors as reviewed root-owned code, not in a writable source checkout; invoke with a fixed trusted Python interpreter, sanitized environment (ignore PYTHONPATH/user site), closed stdin and bounded timeout. This **root-only** grant-store process must never be directly exposed to uploaders, installed setuid, given blanket sudo access, or invoked with sender-supplied scope/UID. All ancestors of the grant-store root must be root-owned and non-writable by group/others; the grant directory is root:publisher group 0750. Root-owned 0600 `device-bindings.json` in the protected root has exact schema:

```json
{"version":1,"publisher_uid":2002,"publisher_gid":2002,"devices":[{"device":123,"uploader_uid":2001,"reader_gid":2004}]}
```

All example IDs are synthetic. Duplicate device IDs or uploader UIDs, root/publisher uploader identity, unsafe configuration, mismatched authenticated UID and changed scope are refused. The grant store uses a directory flock, generates 128-bit random nonce once, syncs a private file and atomically renames without replacement into `grants/<run>.json` with root ownership and 0440 mode. Same scope retry returns the existing nonce only within the original window; any mismatch or orphan issue file refuses. No replacement nonce is issued automatically, even after a crash. Retain the grant file through restore and retention; do not delete/reissue for the same occurrence. The response exposes only sender-facing values, not the UID/GID mapping; send it privately to the same authenticated sender. Neither stdout nor the grant/manifest may enter normal logs. The actual controller must enforce authentication and protect the private pipes (the root grant store trusts its privileged local caller, not a cryptographic authorization token); an expiry/terminal race still cannot create a receipt because admission rechecks SQL under lock. Use bounded external process timeouts and verify both exit codes. There is no public grant endpoint.

## Mandatory operational profile (candidate)

Outside the isolated Laravel testing environment, Verified Receipt activation, reservation, queue dispatch and receipt acceptance require all existing gates, strict boolean `RCONFIG_F02_TRUSTED_DELIVERY_REQUIRED=true`, and canonical Ed25519 public key with sodium. The diagnostic direct receipt path is testing-only. Never deploy with `APP_ENV=testing`; legacy synthetic tests are not an operational profile. Defaults remain dormant, no automatic provisioning or approval. Withdrawal blocks new managed work/receipts; existing pending expiry can continue under its existing runtime gate. Previously accepted historical receipts are not rewritten or assigned fabricated provenance.

## Operator-only local controller (candidate)

`controller.py` joins the already tested grant issuer, publisher and Artisan boundaries for the source-built Docker layout. It is an explicit root-operator command, **not** a sender endpoint, setuid program, unrestricted sudo rule or automatically installed service. Install the three Python modules and all ancestors as root-owned, non-writable reviewed code outside the checkout; use a fixed trusted interpreter with `-E -s -B` and a sanitized environment. A root operator already controls the local Docker daemon; no publisher, uploader or reader receives that access.

The deployer creates a root-owned 0600 `controller.json` in the protected root with exact fields `version: 1`, `container_id` (full 64 lowercase hex ID), `image_id` (sha256: plus 64 lowercase hex), `intake_destination` (absolute normalized mount target). It pins the approved running reader container and its image, rejects privileged/writable-root containers and verifies the exact `published/` bind mount is read-only. This is a conservative preflight, not a full container security audit. It uses only fixed Artisan subcommands via local Docker exec as `1000:33`, the source image's application identity; no shell, arbitrary command or user-selected container. Adaptation for another runtime requires separate review. Do not mount the Docker socket or publisher secrets into application containers.

Each managed sender has a dedicated local non-root UID and private primary group with no shared or extra memberships. Reader group is 33 for this image; the publisher has a distinct UID/GID. Configure the per-device jailed OpenSSH public-key identity and lock separately. Provision `quarantine/<device>/grants/` root:sender-group 0750, outside the writable `incoming/`. Only that authenticated sender may retrieve `grants/<run>.json` using SFTP from its own jail; no writable grant copy or cross-device access. Root creates this sender-facing file with 0440 mode, atomic no-replace and fsync; the authoritative root grant remains separate. Exact retry verifies unchanged bytes; orphan delivery files fail closed and need explicit reconciliation.

Only after approved provisioning, invoke the reviewed installed controller using the protected root and actual occurrence IDs:

```text
/usr/bin/python3 -E -s -B <installed-controller.py> <protected-root> grant <run-id> <device-id> <safe-basename>
/usr/bin/python3 -E -s -B <installed-controller.py> <protected-root> publish <run-id>
```

These are command forms, not commands to run now. The trusted operator selects the run/device/filename; Laravel authorizes their exact pending scope. The controller obtains the uploader UID from protected mapping and delivers only the private sender-facing grant to the corresponding jail. After the sender transfers the backup and completion manifest under the session-lock contract, the operator invokes publish. Controller drops UID/GID for the publisher and supplies only the selected uploader group plus reader group, captures proof privately, checks its bounded framing and passes it to the pinned reader Artisan command on stdin; it outputs only a fixed status and never backup SUCCESS. A failed admission may be retried within the original window without creating a different inode or grant. A timeout may leave already committed work; do not assume refusal means rollback. No automatic cleanup/reissue. Keep claims/grants across backup and restore, and reconcile orphan files explicitly.

Tests exercise real UID separation, grant delivery, issuer and publisher, retry, and fixed Docker invocation contract with mocked Docker metadata/transport (the real Artisan/Horizon chain is separately tested by #380). Actual approved container, SFTP session-lock configuration, sender control workflow, private grant retention, automation/lifecycle and installed staging verification remain release gates. No listener or runtime enabling from this change.

## Offline SFTP provisioning (candidate, Debian 12)

`provision.py` prepares a **fresh** managed layout using approved existing identities and key files. It does not create accounts, generate or rotate credentials, start or enable sshd, change firewall/network settings, or overwrite existing paths. Only Debian 12 with the tested OpenSSH external SFTP subsystem, util-linux flock, local filesystem and source-built Docker reader group 33 is in this initial profile; verify the actual target OS before choosing it. Other distributions need their own reviewed runtime packaging.

Before invocation, the authorized administrator must separately approve dedicated Unix identities, key ownership, listener address/port and network isolation. Managed sender accounts have a unique primary group, no additional memberships, a locked password, and `/bin/sh` for the forced jailed subsystem. They must be excluded from **all other** SSH services and interactive/local login paths. Do not reuse ordinary local users. Root owns the protected absolute root (mode 0755), all ancestors and `device-bindings.json` (0600). Pre-provision `host_ed25519` (root 0600), `publisher.pem` (publisher 0600), and root-protected `sender-keys/<device>.pub` containing each distinct bare Ed25519 public key (no options/comments). Host key and signer key are separate; keep private keys outside Git and normal logs. Provision the existing OS package/runtime prerequisites and root-owned `/run/sshd` separately. No secrets are generated or displayed by the provisioner.

Install `provision.py`, `controller.py`, `issue_grant.py` and `publish.py` in reviewed root-owned code, outside the writable checkout. The command form is:

```text
/usr/bin/python3 -E -s -B <installed-provision.py> --apply-offline <protected-root> <approved-listen-IP> <approved-high-port>
```

Not a command to run now. The explicit IP must not be wildcard/multicast; port is 1024–65535. This is not a network approval. Keep the listener private, and review address ownership, firewall, SSH account exclusion, storage/mounts, host-key distribution and logging before starting it. No configuration is appended to the system sshd. The provisioner validates approved inputs, checks distinct public keys and existing Unix groups, builds a new root-owned per-device chroot with a read-only grant directory, uploader-owned incoming directory, copied trusted package runtime (fixed binaries and loader dependencies), minimal identity files and /dev/null, and the same root-owned per-sender lock used by the publisher. Package updates require revalidation/rebuilding the jailed runtime; never blindly overwrite a live jail. The forced SFTP wrapper serializes **all** sessions with an exclusive flock, including grant reads, until the SFTP child exits. No concurrent writers per device, no shell/PTY/forwarding or password login. It produces separate `sshd.conf` with explicit ListenAddress, AllowUsers and per-user ChrootDirectory, runs actual chroot subsystem preflight and `sshd -t`, and writes `provisioned-v1` only after all checks pass.

Existing layout paths, duplicate keys, unsafe ancestry or invalid input refuse. Failure during creation may leave a partial layout: do not auto-delete, retry, replace, rotate or reissue; inspect privately and reconcile explicitly while the listener is stopped. Preserve the authoritative grants/claims and publisher key across restore. The completion marker proves offline provisioning only, not a running or approved service. CI exercises the same provisioner with actual isolated loopback OpenSSH, two independent senders, private grant download, write refusal, cross-sender isolation and live session locking. Installed staging, network approval and lifecycle automation remain required.

## Bounded managed scheduler reconciliation (candidate)

The local operator can explicitly enable one managed rule per enrolled device using root-owned 0600 `automation.json` in the protected root. Schema (synthetic IDs):

```json
{"version":1,"devices":[{"device":123,"rule":456,"filename":"backup-{run}.cfg"}]}
```

The filename is a literal ASCII basename template containing exactly one `{run}` placeholder; generated names must match the configured rule glob/regex. The run ID prevents routine filename reuse. Existing fixed-name senders are not silently changed: they must support the managed grant protocol and unique names, otherwise use Local Presence. One device/rule entry each, no wildcard enrollment or sender-selected policy.

After approved provisioning and review, a separately configured host timer can invoke the installed controller with `tick <device-id>` (same protected-root argument as the manual commands). No timer is installed or enabled by this PR. The root-owned offline provisioning marker, mapping and policy are required. The tick holds a nonblocking per-device directory lock to prevent duplicate timer execution, asks the pinned reader using fixed local `rconfig:f02-next-managed-delivery`, and chooses one actual pending SQL occurrence in its original UTC window. An admitted pending run takes priority until SUCCESS/failure/deadline; otherwise reservation ID order avoids a later catch-up slot displacing an already issued grant. An inconsistent/foreign rule refuses. No new SQL slot, TTL extension, nonce regeneration, arbitrary shell or sender credentials. Grant scope is independently reauthorized under the SQL lock and the exact enrolled rule is checked before issuing; before publication it reads the selection again. Each attempt is bounded and returns idle, awaiting receipt, selection changed, admitted (not SUCCESS), or a redacted refusal. The SQL worker remains the sole receipt authority.

Before the sender has supplied a matching manifest, a tick may deliver the grant then return refusal; retry on the next approved cadence, never generate a replacement nonce. Treat repeated refusal as a diagnostic requiring investigation, not backup SUCCESS or immediate definitive FAILURE. Deadline and failure remain rConfig's responsibility. Actual sender must obtain the private grant, upload the granted file and matching completion manifest; the controller does not regenerate the device backup. Manual controller invocations must be serialized with the timer by the operator. Do not mix multiple rules for one managed sender, concurrent independent publishers, or manual grant issuance with automation. A recovered earlier slot may expire while an existing pending delivery is active; this is conservative rather than misattributing a file. Schedule spacing and transfer windows must be validated during staging. No automatic cleanup of grants, claims, incoming or published data; retention and quota policy need explicit approval.

## Release limits

The managed sender→publisher→Artisan→Horizon chain and mandatory operational policy have passed hosted CI (#380/#381). The operator controller adds private grant distribution and local orchestration; the offline provisioner prepares the protected SFTP layout without starting a service. The bounded tick candidate connects the scheduler to the local grant/publication path. Actual installed timer, sender protocol integration, retention and staging approval remain gates. No default enable, VM change or production deploy.
