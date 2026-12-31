# RC7b — final release decision record

Date: 2026-12-31. Status: **owner accepts the unchanged candidate for authorized own-environment production use; deployment-specific change approval and public binary publication remain separate.** Tracking: #424 and #463.

## Frozen candidate and evidence boundary

- Linux amd64, source `5afafc8f0d4aa1045f558ef2f4bc63a042b78767`, tree `2cb6a4dd916a7c7ac9f8dc4ea6d3d9b98767842b`.
- Bundle SHA256 of SHA256SUMS: `61cac466094e612573d0db66085129fa6c2daf6a4ca911d98d59f9b774d817f5`. Exact five image IDs are recorded in [PROGRESS.md](PROGRESS.md) and the frozen manifest. DB/Redis are unchanged from RC6.
- Base `custom` at `5002b086ec261cf8e002ca1814745c8bd9a549b5` differs from the frozen source only in `docs/PROGRESS.md` (GitHub compare verified). This decision record is documentation-only; it does not change or relabel the actual candidate source/tree, trigger a new candidate build, or replace its source archive.

## Evidence accepted for review

| Area | Evidence and scope |
|---|---|
| Locked app dependencies | Previously audited exact Composer, npm and hash-locked Python manifests/locks; all five SHA256 checks repeated against the frozen source, no changed lock. See [RELEASE_G1.md](RELEASE_G1.md). |
| Functionality / recovery | RC6 independent full native, Local Presence, Managed SFTP, synthetic notification, idempotency, recreation, 14-volume checkpoint and isolated full restore. RC7b independent first install, HTTPS, unconfigured SAML denial, all-mode commissioning, SFTP authentication and credential rotation/revocation. Preserve these as separately identified evidence, not a claim that RC6 full recovery was repeated on RC7b. See [#424](https://github.com/pienzo/rconfig-v8-custom/issues/424). |
| Actual integrations | SMTP acceptance and actual receipt; Telegram receipt confirmed by operator after correcting the chat ID. Synthetic worker/ledger tests complementary. [Recorded acceptance](https://github.com/pienzo/rconfig-v8-custom/issues/424#issuecomment-8236281226). Official WhatsApp retained, disabled by default; live Meta onboarding and delivery deferred explicitly by owner [scope decision](https://github.com/pienzo/rconfig-v8-custom/issues/424#issuecomment-8233470328). No actual SAML/OAuth provider acceptance claimed; leave optional unvalidated auth integrations unconfigured. |
| Runtime security | Frozen exact image reports and targeted runtime exposure review; no privileged production containers or required host disk/mount preparation. Core backup modes and portable Compose workflow preserved. Findings are not suppressed. |
| Source and notice collection | The operator verified all 24 completed evidence files against a final SHA256SUMS. OS inventories, four Debian/Ubuntu notice archives, Composer 165 notice files, Python distribution metadata, project LICENSE and audited lockfiles, Redis source/notices and Alpine package records collected; failed empty archive explicitly excluded. [Collection record](https://github.com/pienzo/rconfig-v8-custom/issues/463#issuecomment-8237434539). RC6 gosu exact source/vendor/notices remain evidence for the unchanged MariaDB image. |

Operator terminal output and confirmations are independent reported evidence, not direct VM access by the GitHub connector. No further blanket manual functional, performance or recovery retest is proposed absent a material change or evidenced regression; gate approval is separate from collection or CI success.

## G1/G3: residual vulnerability decision

Exact normalized RC6/RC7b Critical/High findings and package identities match; the advisory database snapshots differ. RC7b has 5 Critical and 320 High package/image findings (2 distinct Critical and 48 distinct High CVEs); no indicated fixed-version entries at these severities in collected reports. DB and Redis have zero Critical/High. These are not zero-risk findings.

- [CVE-2026-6653](https://security-tracker.debian.org/tracker/CVE-2026-6653), libxml2, app/init: potential XML-input denial of service; unconfigured SAML guard verified, not proof that all XML paths are unreachable.
- [CVE-2026-60002](https://security-tracker.debian.org/tracker/CVE-2026-60002), OpenSSH SFTP packages: Debian tracker notes client-side only and Trixie minor-issue/no DSA disposition on review date. The managed ingress configuration restricts authentication and forces the subsystem; this does not remove a vulnerability in installed packages or establish all client paths unreachable.
- Remaining High findings have no indicated available fix in the frozen reports. Individual reachability has not been established for every finding. Preserve full reports, review new vendor fixes/advisories, and do not claim blanket false positives.

**Owner decision (2026-12-31, [record](https://github.com/pienzo/rconfig-v8-custom/pull/482#issuecomment-8237893394)):** accepted the documented remaining exposure for this exact candidate in an authorized controlled production environment, with actual host ingress/egress managed by the operator, authenticated access, unconfigured optional providers left closed, and review by 2027-01-30 (within 30 days) or sooner if a relevant fix or exposure change is identified. If any risk is unacceptable, stop and remediate that specific issue. This authorization is bounded, not an automatic waiver or recommendation to expose services publicly.

## G1: distribution scope

Exact Redis 7.4.12 build history matches official build ARG URL and SHA256. The GitHub tag archive SHA256 `324ab63d55c607639b419f547b213c62ae39ff50e09870e450a11c272567b84f` was verified; original LICENSE.txt and REDISCONTRIBUTIONS.txt retained, and all 20 Alpine package records collected. Redis 7.4's RSALv2/SSPLv1 options are distinct from Core GPLv3 ([Redis licensing](https://redis.io/legal/licenses/)). Retain exact build history and source archive. The inherited root MIT manifest labels do not establish an alternative license grant; preserve Core GPLv3 notices.

For **third-party redistribution of the downloadable binary bundle**, the evidence collection does not yet establish equivalent access to exact corresponding source as applicable for each redistributed package or the completeness of bundled frontend notices. The [G1 distribution checklist](RELEASE_G1.md#distribution-evidence-still-required) remains applicable (including [GPLv3 section 6](https://www.gnu.org/licenses/gpl-3.0.html#section6)). Preserve exact source/notice access and confirm redistribution rights; no assumption that a mutable source link or package inventory is sufficient.

Owner-approved scope and remaining distribution path:
1. Approved: use the exact frozen bundle for use within the authorized operator's own environment, subject to all applicable gate approvals and no transfer to third parties. This does not publish binaries or certify public redistribution. No new build required.
2. Not approved: keep public binary publication pending focused source/notice distribution review. A source publication, if separately authorized and compliant, must be labelled source-only and not represented as a ready-to-run binary download. Public source already exists; this record does not change its license.

## G6 — recorded candidate approval and remaining deployment decisions

- Owner explicitly confirmed RC7b unchanged for scoped production use in their authorized environment, accepting the bounded residual risks above. Record review by 2027-01-30 or earlier on relevant changes. Retain all gate evidence and the exact immutable manifest; this does not authorize distribution to third parties.
- Optional WhatsApp deferral already recorded; do not activate unvalidated identity providers.
- Confirm authorized installation/change window and rollback plan before any production action. The verified bundle remains offline, installation uses Compose and guided commissioning; no dedicated disk, mandatory formatting, host SFTP service or additional runtime dependency.
- Public binary release requires separate distribution clearance and explicit publication approval.

Do not change runtime code or rebuild merely to publish this record. No release tag, registry push, upload or production changes from this documentation PR. The owner decision is explicitly recorded, not inferred from CI.
