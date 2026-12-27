# G1 — Source, dependency and distribution review

Status: **OPEN — not release approval.** Tracking: #424, #463. Evidence
baseline: `0ef27e2c905303f0899fb3405aa55b1d7d98bdfc` (merged #462,
tree `43abaf619990a1b5fbd5885e6e5377b03cba2938`).

## Source identity and license evidence

The base is upstream [Core 8.3.6 at the peeled commit
`f62686e09b1350a526fe662783f875deba28b42c`](https://github.com/rconfig/rconfig/tree/f62686e09b1350a526fe662783f875deba28b42c).
The following Git blobs match upstream exactly:

| File | Blob SHA | Observation |
|---|---|---|
| LICENSE.txt | `61d18602bd64e167b6fe05ee64bcd79bc67157fb` | GNU GPL version 3 text |
| README.md | `7c726c1a4a0d019e0e22e727a6ad07071bc1882c` | License points to LICENSE.txt; Professional excluded |
| composer.json | `b95b4e700b2e0c2b4295fb7644b110779aa8e1b0` | Root metadata says MIT |
| package.json | `d97c2fdf4eacfc98a870348946a48a8b0496f5c7` | Root metadata says MIT |
| composer.lock | `f05c59bd9246c8c8cb71aebc07901c9b45ecd4b4` | Exact upstream lock |
| package-lock.json | `91aa4a34333c3be8b0e7a98f41c0bcab638ee8ac` | Exact upstream lock |

This discrepancy predates Custom. Treat the GPLv3 license file and preserved
upstream notices conservatively as the project basis. Do not silently relicense
upstream code or alter manifest metadata as an assumed grant of rights.
Document the inconsistency for maintainer clarification/distribution review.
Custom development targets Core only, not the excluded Professional edition.

## Locked source dependency inventory

These are manifest entries, not a measured runtime SBOM:

- Composer: 130 non-dev packages and 55 dev packages. Non-dev declarations
  contain MIT, BSD-3-Clause, Apache-2.0 and two multiple-license packages.
  `nette/schema v1.4.0` and `nette/utils v4.1.6` list BSD-3-Clause,
  GPL-2.0-only and GPL-3.0-only. Their exact upstream
  [schema license](https://github.com/nette/schema/blob/af9fa8a86bfca9b02b10346220db26e62ef942ec/license.md)
  and [utils license](https://github.com/nette/utils/blob/6bf24518accf32cf845bca305e0b92078700fd01/license.md)
  explicitly offer alternative licenses; not a pair of mandatory GPLv2-only
  dependencies. Retain the applicable notices.
- npm: 776 non-root lock entries (including dev, optional, platform-specific
  and nested entries). Every entry has declared license metadata. In addition
  to MIT/BSD/Apache/ISC, entries include MIT-0, 0BSD, BlueOak-1.0.0, PSF-2.0,
  MPL-2.0, CC-BY-4.0 and CC0-1.0 or alternative expressions. These are
  declarations, not proof of correct licensing or bundled-asset coverage.
- Managed SFTP: 15 exact, SHA256-hashed Python requirements, blob
  `5523536a43b8b5e1d0c15b02eeba7eccc7e0b1e5`. Installed wheel license/notice
  extraction remains necessary. The lock is for Linux amd64 / CPython 3.12.

## Advisory audit — explicit release blocker

The successful #462 [Vitest job](https://github.com/pienzo/rconfig-v8-custom/actions/runs/51985451922/job/160731354817)
also reported **22 npm vulnerabilities (2 low, 8 moderate, 11 high, 1 critical)**
in its npm install output. Test success is not a dependency-security pass.
Specific advisory identifiers, resolved paths, affected version ranges and
impact are not established by that summary.

The dedicated release locked dependency audit workflow reports full and
non-dev npm and Composer audits, plus the exact hash-pinned Managed SFTP Python
requirements. It uses
[npm audit](https://docs.npmjs.com/cli/v11/commands/npm-audit/),
[Composer audit](https://getcomposer.org/doc/03-cli.md#audit) and
[pip-audit v2.10.1](https://github.com/pypa/pip-audit/tree/v2.10.1).
No app dependencies are installed or updated by these audits; the isolated
Python audit tool is installed only on a disposable hosted runner. No automatic
fix, ignored vulnerability, severity downgrade, secret, or release publication.
Any nonzero advisory/tool result fails the relevant job. Python coverage must
match every exact locked requirement; skipped results refuse.

Use the full and non-dev results to triage runtime, browser bundle, build and
test applicability. The npm non-dev view does not prove which modules Vite
actually emits, and dev-only issues may affect the build supply chain. Do not
use a blanket `npm audit fix --force` or change the Core version to bypass the
audit. Make reviewed targeted upgrades with regression tests; any remaining
risk must be explicit, bounded and approved by the release owner. Keep the
audit date, exact lock hashes and findings for the eventual release revision.

## Distribution evidence still required

The existing offline candidate exporter includes the exact Git archive,
including LICENSE.txt, build recipes and Compose scripts, and binds its tree,
revision and five image IDs into the bundle manifest/checksums. This is a
useful corresponding-source starting point, not yet proof that every
distributed component is covered by its source and license obligations.

Before approving distribution:

1. Retain the upstream base and exact custom release revision, change history,
   source archive and build/install scripts; identify the Custom modifications.
   Preserve existing copyright and license notices and review the inherited
   root metadata discrepancy. Use the actual license text (including GPLv3
   sections 4–6) as the distribution checklist, not a package manifest alone.
2. Inventory **the actual five immutable image IDs**: app, coordinator,
   SFTP, MariaDB and Redis. Review installed OS/PHP/PECL/Python packages,
   compiled frontend, vendored assets and their notices, and appropriate
   exact source availability for redistributed components. The base image tags
   and apt repositories in Dockerfiles are not immutable source inventories.
   A Git archive of this fork alone does not establish coverage of base images
   or third-party binary artifacts.
3. Scan the actual image IDs for known vulnerabilities and inventory installed
   packages; compare against the lock audit. Retain reports and review any
   findings with a named disposition. No claim of absence of vulnerabilities
   or automatic certification follows from either source or image scanning.
4. Include appropriate corresponding-source access and notices with the final
   downloadable package, not only a mutable upstream branch link; verify the
   archive and release manifest. Validate the final image/source identity, not
   just the older independent RC3. No public release or production install
   before explicit G1–G6 approval.

No additional runtime dependency, host prerequisite, storage constraint or
service is introduced by this audit.

## 2026-12-26 — targeted dependency remediation candidate

The exact npm graph from Core integration `448277c788db02a8c4f5d517aacd146f470a79c2` had the same original manifest and lock blobs as this audit branch. [Isolated run 52008432627](https://github.com/pienzo/rconfig-v8-custom/actions/runs/52008432627) verified both full and omit-dev audits with zero advisories, clean `npm ci --ignore-scripts`, and synthetic js-beautify, glob, editorconfig and stylus compatibility. The candidate removes the unused shadcn-vue development CLI, leaves the Monaco and Vue test-utils declared ranges unchanged, and scopes DOMPurify/glob/editorconfig overrides. The exact runner patch and both resulting files were independently hash-verified. Full normal CI still applies to this branch. Temporary resolver workflow removed; future diagnostics run only on a separate branch.

Composer remediation remains deliberately unmerged: [run 52008106991](https://github.com/pienzo/rconfig-v8-custom/actions/runs/52008106991) resolved zero full/runtime advisories using official phpseclib3_compat 1.0.0, phpseclib 4.0.5, LightSAML 6.2.3 and xmlseclibs 5.0.3. [Exact-lock runtime smoke 52009077990](https://github.com/pienzo/rconfig-v8-custom/actions/runs/52009077990) passed synthetic SAML RSA SHA-256 signing/verification, tampered-data refusal, wrong-certificate refusal and direct RSA compatibility. The compatibility package does not emulate all phpseclib3 ASN.1 methods; xmlseclibs uses an ASN.1 fallback in key-type recognition, so further review is mandatory before promoting the Composer lock. No gate waiver, no release authorization; the existing Composer audit will remain failing until a safe candidate is applied. Existing SAML feature is not removed.

## 2026-12-26 — native cryptography candidate supersedes shim exploration

Core 8.3.10 #466 passed all 17 hosted jobs and was merged at `b5a94fa40438eaf23eb80eaeeec3714cca376a06`; comparison to the exact tested head `448277c788db02a8c4f5d517aacd146f470a79c2` found no changed files. #464 frontend candidate `2b36e177cd9083331bc9938692d8d521e2398f3b` passed 18/19 hosted jobs; sole remaining failure was the original Composer graph, not npm or functional regressions.

Official phpseclib 3.0.60 is available (patched native 3.x, source `569e9eb99acf2dc7240bfbabdae237ea8e60d5b5`). [Diagnostic 52017671375](https://github.com/pienzo/rconfig-v8-custom/actions/runs/52017671375) showed that retaining Laravel Socialite ^5.31 requires phpseclib 4 and therefore cannot coexist with native 3. [Diagnostic 52018024866](https://github.com/pienzo/rconfig-v8-custom/actions/runs/52018024866) resolved native phpseclib 3.0.60, Socialite v5.30.0, LightSAML 6.2.3 and XMLSecLibs 5.0.3; full/no-dev Composer audit both zero, real install, synthetic SAML/RSA signing and rejection of altered data/wrong certificates, SSH constructor/algorithm/ANSI API smoke, ASN.1 API all passed. Exact patch SHA-256 `2bea8ac7924168e0ad176ced5f844e2f5e4256098873385e76da4d43680b3e50`, manifest and lock independently reconstructed with matching hashes. No pretend provides, no ignored advisories, no vendor crypto patches. Temporary compatibility decision: pin Socialite v5.30.0 instead of ^5.31 and use native supported phpseclib ^3.0.60 until upstream dependencies converge on v4; five exact Core SSH/ANSI imports changed to the v3 namespace (standard API). The newer Socialite release changes relative OAuth redirects to use the configured app URL, not request origin. Preserve that behaviour explicitly for the three supported OAuth providers, both before redirect and before callback; SAML configuration is unchanged. Upstream later changes for Guzzle 8 (Core stays ^7.6) and unsupported provider integrations are not used; the temporary dependency selection still requires actual CI and authorised provider acceptance. Maintain upstream updates and revisit this pin once official compatible releases exist. Permanent regression tests exercise native ASN.1 and synthetic SAML signing/refusals plus trusted OAuth callback origin. No release approval, no deployment, no change to the G1 security audit. All checks on the combined head are mandatory.


## 2026-12-27 — locked dependency audit accepted; actual image evidence remains open

[Run 52033354376](https://github.com/pienzo/rconfig-v8-custom/actions/runs/52033354376)
on #464 exact head `8a8873e8c7f248dbfba5589830c290ee559c2d33`
passed all three audit jobs. Composer full and no-dev reported no advisories
or abandoned packages; npm full and omit-dev reported an empty findings map;
Python covered all 15 locked requirements with no known vulnerabilities.
All 19 hosted jobs passed. Merge `f7bbcfd5b60003ab536cb007796054d93531ea25`
has the exact tested tree `62c330a8a995ade940e6504ba1e9f16460ed0360`.
The #468 UI repair subsequently merged at
`e35eaa0a74249cea559322810ab6886bd0370d5a` with 15/15 checks and identical
tested tree. All five audited manifest/lock Git blobs and LICENSE.txt are
unchanged between those merges. Exact SHA256 recorded by the audit:

| File | SHA256 |
|---|---|
| composer.json | `cabdc5aba0d350a96b8516ccebf37c30cd4924fe7f49da3c87dc7cba63212b48` |
| composer.lock | `22f3a232532fc971f738b5474e552ebe329c31512e50a49f6fde9c541b8640e9` |
| package.json | `7ee4cf9399f5d6978b65821839a4a9d836162498480b558a95e9d770b345c3fa` |
| package-lock.json | `95b43e4bb39b22b4f5803089b353eefd3d27bcbf97534705783114145ea3facc` |
| tools/f02/portable/requirements.amd64-py312.txt | `bc9fa8aa3bffef499b85bccd6c5eb4f2fe7183f61a5aec42be3e425d394368b5` |

This closes the earlier locked-advisory failure, not the G1 distribution gate.
The temporary native cryptography/Socialite compatibility choice remains
subject to authorized provider tests and upstream maintenance.

### Exact image evidence collector (#469)

Run only on the authorized release builder/scanning environment after building
and exporting the **new** five-image candidate. Not an installation step.
Use an independently approved Trivy executable with its expected binary SHA256
from trusted acquisition/verification, not a hash of an unverified download.
No scanner package or additional host privilege is required on a customer VM.
The collector checks the authenticated bundle checksum fingerprint, v2 manifest,
local immutable IDs/revision/coordinator ancestry, scanner binary hash, exclusive
output directory and free space. It saves one local image alias at a time,
requires exactly one matching Docker archive tag, and verifies its config digest
against the exact immutable image ID for classic Docker. For containerd-backed
Docker, it locates the expected target digest in the OCI export index, verifies
each selected descriptor's size and digest through the unique Linux/amd64 image
manifest, binds the Docker archive config to that manifest, and hashes every
layer at the Docker archive path against the ordered OCI layer descriptors.
Non-target platform manifests/attestations are not the scan target. Trivy archive
ImageID is the verified config digest, not the OCI index/manifest digest; a
conflicting reported identity is refused. No container is started, no app
image is pulled, no Docker configuration changed and no volume is mounted.

Example (release builder, paths and SHA256 values supplied by the release operator):

```sh
python3 -B tools/release/image_evidence.py \
  --bundle "$BUNDLE" --expected-sums-sha256 "$SUMS_SHA" \
  --destination "$EVIDENCE" --trivy "$TRIVY_BINARY" \
  --trivy-sha256 "$TRIVY_BINARY_SHA256" --check
# After successful read-only check, repeat with --collect instead of --check.
```

All paths must be canonical absolute paths; destination must be absent and outside
the bundle. Collection downloads the public advisory database into a private
temporary cache, freezes its digest/metadata for all five scans, and uses
[Trivy image archive input](https://trivy.dev/docs/latest/guide/references/configuration/cli/trivy_image/)
with JSON all-package and full-license inventory plus vulnerability findings at
all severities. No ignore rules, unfixed-only filter or external dependency API
lookups; an unexpected need for the Java advisory DB is a refusal to review,
not permission to skip coverage. The exact executable hash and version, database
metadata/hash, source revision/tree, bundle checksum fingerprint, collector and
bundle-helper SHA256, per-image ID/config digest and identity kind (plus OCI
platform manifest digest when applicable), reports and private diagnostic logs
are retained with SHA256SUMS. A frozen runtime bundle can be scanned with a
subsequently reviewed release-builder-only collector without rebuilding or
altering that bundle; retain the collector commit and its separately recorded
hashes. The candidate source/tree remains the value from the verified bundle. The full database is not
retained by this helper; its digest and metadata identify the scanned snapshot.
Temporary image archives/cache are removed. A failed check writes nothing;
an interrupted collection leaves a private incomplete directory for review
(no final checksums); never overwrite it.

`G1_IMAGE_EVIDENCE_COLLECTED` certifies only completion and identity of collection.
Trivy findings, license classifications and OS package completeness beyond the
scanner's coverage require human review. Reports may contain embedded build
metadata, keep them private until reviewed. No real device data or credentials
should be part of any candidate image. Review all findings and corresponding
source/notices; no auto-fix, waiver or certification. Actual RC4 reports still
required. See the [database options](https://trivy.dev/docs/dev/configuration/db/)
and [JSON format](https://github.com/aquasecurity/trivy/blob/main/docs/guide/configuration/reporting.md).

### RC4 containerd archive correction (2026-12-27)

Independent release builder diagnosis: Docker Engine 29.10.0, overlayfs
containerd snapshotter, exact bundle/local image checks passed. The app ID was
an OCI index digest; its unique Linux/amd64 manifest pointed to the saved config
SHA256 and matching RootFS diff IDs, while the separate attestation referenced a
different config. The previous config-only assumption refused collection before
Trivy scanned the first image. No runtime container or frozen bundle changed.
The corrected helper does not waive identity checking. Synthetic regression
covers direct OCI manifests and indexes with attestations, tampered descriptors,
wrong configs/layers/platforms, ambiguous selection and the scanner config ID.
Actual five-image scan and findings review remain mandatory; retain failed
partial evidence and use a new destination when re-running.

### RC4 vulnerability review and next candidate (#472, 2026-12-27)

Five exact RC4 image inventories were collected with verified Trivy 0.77.0 and
the corrected collector; all reports matched the frozen bundle. Raw Critical/
High findings were app 13/611, init 13/609, SFTP 5/102, MariaDB 1/31, Redis
0/13. Counts are package/image findings, not unique vulnerabilities or proof
of exploitability. Development headers alone (`linux-libc-dev`) account for
5 Critical and 354 High findings per app/initializer image; the four Apache
packages report the same critical advisory. Removing unnecessary build tools
and Vim from the final image (not from the web template editor) reduces
runtime exposure without changing the backup protocols. PHP/Apache and the
SFTP runtime move to Debian 13 Trixie; the digest helper builds on the same
distribution. Preserve runtime libraries and all existing PHP extensions and
application CLI utilities; require the patched Apache package and verify
the runtime package/extension contract at image build time. Keep SFTP on
Python 3.12 with the same hash-locked wheels. No host dependency or additional
filesystem constraint.

Official security references for triage: [Apache CVE-2026-137827](https://security-tracker.debian.org/tracker/CVE-2026-137827),
[SQLite CVE-2025-7458](https://security-tracker.debian.org/tracker/CVE-2025-7458),
[zlib CVE-2023-45853](https://security-tracker.debian.org/tracker/CVE-2023-45853),
[OpenSSH CVE-2026-60002](https://security-tracker.debian.org/tracker/CVE-2026-60002),
[libxml2 CVE-2026-6653](https://security-tracker.debian.org/tracker/CVE-2026-6653).
Treat reported fixed versions as remediation leads rather than proof of a
patched deployed image. OpenSSH/libxml2 residuals need exact package and
applicability review; the MariaDB Go binary findings require identifying the
actual binary/toolchain (refreshing the base alone may not fix it).
Test refreshed official `mariadb:10.11.20-noble` and
`redis:7.4.12-alpine3.22` in the same disposable production/portable suite;
retain explicit image-tag allowlists. No data migration or host installation
is authorized by this change.

After hosted CI succeeds and the reviewed candidate is integrated, rebuild
app and SFTP with fresh bases and no cached package-install layers
(`--pull --no-cache`), then build the coordinator against the exact newly
built local app (`--pull=false --no-cache`). Pull the exact reviewed DB and
Redis tags, verify immutable IDs, and make a **new** five-image bundle.
Keep the original RC4 bundle and evidence unchanged. Scan all five new
immutable images with the verified collector and review all remaining
findings and licenses, including the actual MariaDB Go binary target.
Re-run the complete portable functional and recovery acceptance with the
new images; a successful CI build, smaller count, or fixed-version field
is not release approval. No finding is suppressed or waived.

### RC5 measured findings and focused infrastructure remediation (#474)

RC5 source `fe4d5b9523c0a058f6dbec32b13613b129047b57`, tree
`6c49f33dd9db5150bb247861959431932e461ad9`, checksum-list SHA256
`de142978ee3f1368e3edb80a459bd494cfab2c4f07ffddc0f621c118202db19e`.
All five reports and local image identities passed. Raw Critical/High findings
fell from 32/1366 to 6/364; the advisory DB changed between candidates.
The targeted review found no fixed-version entries for Critical/High on
app, init or SFTP. All indicated fixes were on DB (one Critical and 29 High
in Go stdlib metadata of `/usr/local/bin/gosu`, two High in login/passwd)
and Redis (13 High in BusyBox and OpenSSL packages). The Redis ID was unchanged
from RC4. No source scanner suppression or severity recategorization.

- Preserve MariaDB 10.11.20 Noble and Redis 7.4.12 Alpine 3.22 upstream runtime
  behavior. The two new recipes are
  `docker/production/MariaDB.Dockerfile` and `docker/production/Redis.Dockerfile`.
  Only the MariaDB OS account utilities are upgraded; the same gosu 1.20 source
  is rebuilt at exact Git commit `29b939aa5bd4dc588af765b8248f6e39150d2565`
  with Go 1.27.5, original checksummed modules, CGO disabled and no toolchain in
  the final image. The binary build metadata, original source, vendored
  dependency sources/notice files, license files and source references are
  retained at `/usr/share/doc/rconfig-gosu/`. This is not a claim that all
  Go advisories were reachable, nor full third-party distribution approval.
  Validate gosu version and actual mysql UID/GID drop; do not override the
  official entrypoint or server version. [Upstream source](https://github.com/tianon/gosu/tree/29b939aa5bd4dc588af765b8248f6e39150d2565),
  [Go release](https://go.dev/doc/devel/release#go1.27.5),
  [Ubuntu USN-9867-1](https://ubuntu.com/security/notices/USN-9867-1).
- Upgrade Redis's Alpine 3.22 OS packages from its configured signed
  repositories; require BusyBox components >= 1.37.0-r24 and OpenSSL libraries
  >= 3.5.10-r0, and verify Redis 7.4.12. [BusyBox](https://pkgs.alpinelinux.org/package/v3.22/main/x86_64/busybox),
  [OpenSSL](https://pkgs.alpinelinux.org/package/v3.22/main/x86_64/libssl3).
- Build the production CI derivatives with exact local tags and verify
  revision/role labels before bootstrap; retain previous explicit allowlists.
  The existing real production and portable suites and five-image exporter run
  with the derivatives. No host dependency, port, Compose deployment or
  storage change. New independently built bundle and five-image rescan are
  required; retain RC5 and all evidence.
- Remaining Debian Critical entries represent libxml2 CVE-2026-6653 and
  OpenSSH CVE-2026-60002 (client-side; Debian stable no DSA/minor).
  Do not import unstable distribution packages or automatically ignore the
  findings. Record applicability review and named release-owner disposition,
  including all remaining High and licensing/source evidence, before approval.
