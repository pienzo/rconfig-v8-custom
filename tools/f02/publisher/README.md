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

The uploader must be isolated from the protected ancestors, grants, key, claims, published/private directories and every other device. Every writer session must hold a shared flock on the **same root-owned lock inode** before accessing the incoming directory and until all writer descriptors are closed. The publisher holds the exclusive lock through copying, durable claim, rename and signature. Merely configuring SFTP/FTP/FTPS does not satisfy this contract. No unapproved protocol wrapper is installed by this PR. Use local Linux filesystem with reliable flock, fsync, renameat2(RENAME_NOREPLACE), memfd and matching inode/device metadata in the reader mount. No NFS or cross-filesystem fallback. Run under a bounded external process timeout.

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

## Release limits

The producer and local grant-store candidate supply the core authority and bounded recovery path, not the actual authenticated controller integration, systemd/sshd configuration or staging approval. The test uses disposable separated Unix identities, real protected files, lock, OpenSSL and native digest; prior SFTP tests remain separate. The complete authorized sender→publisher→Artisan→Horizon chain and mandatory strict activation policy remain gates. No default enable, VM change or production deploy.
