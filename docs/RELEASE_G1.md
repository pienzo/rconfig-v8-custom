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
