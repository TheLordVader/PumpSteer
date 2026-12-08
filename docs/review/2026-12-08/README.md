# PumpSteer Code Review Package — `3.1.0-beta.2` & `3.2.0-beta.1` (2026-12-08)

Independent code review bundle published on branch [`review/v3.1.0-beta.2-and-v3.2.0-beta.1-20261208`](https://github.com/TheLordVader/PumpSteer/tree/review/v3.1.0-beta.2-and-v3.2.0-beta.1-20261208) in `TheLordVader/PumpSteer` for **ChatGPT & Codex**.

## Branches & Exact Commits Under Review

| Release Candidate | Branch | Full Commit SHA | Status |
|---|---|---|---|
| **PumpSteer `3.1.0-beta.2`** | [`fix/heps-v3.1.0-beta.2`](https://github.com/TheLordVader/PumpSteer/tree/fix/heps-v3.1.0-beta.2) | [`6b77bdbe09af31603bc12695bc6bc92bbd4d1828`](https://github.com/TheLordVader/PumpSteer/commit/6b77bdbe09af31603bc12695bc6bc92bbd4d1828) | Finalized hotfix above `3.1.0-beta.1` (`d88fd33`) |
| **PumpSteer `3.2.0-beta.1`** | [`feat/v3.2.0-beta.1`](https://github.com/TheLordVader/PumpSteer/tree/feat/v3.2.0-beta.1) | [`a1ab115bc551748f211f73d2fde67a430fef2871`](https://github.com/TheLordVader/PumpSteer/commit/a1ab115bc551748f211f73d2fde67a430fef2871) | Finalized opt-in self-learning HEPS + Base UI separation |
| **Baseline `3.1.0-beta.1`** | [`feat/heps-v3.1.0-beta.1`](https://github.com/TheLordVader/PumpSteer/tree/feat/heps-v3.1.0-beta.1) | [`d88fd33062b615a6d38e56eb52685fba1eff2df1`](https://github.com/TheLordVader/PumpSteer/commit/d88fd33062b615a6d38e56eb52685fba1eff2df1) | Common base |

### GitHub Diff Comparisons

- **`3.1.0-beta.1` -> `3.1.0-beta.2`:** [`d88fd33...6b77bdb`](https://github.com/TheLordVader/PumpSteer/compare/d88fd33062b615a6d38e56eb52685fba1eff2df1...6b77bdbe09af31603bc12695bc6bc92bbd4d1828)
- **`3.1.0-beta.1` -> `3.2.0-beta.1`:** [`d88fd33...a1ab115`](https://github.com/TheLordVader/PumpSteer/compare/d88fd33062b615a6d38e56eb52685fba1eff2df1...a1ab115bc551748f211f73d2fde67a430fef2871)
- **`3.1.0-beta.2` -> `3.2.0-beta.1`:** [`6b77bdb...a1ab115`](https://github.com/TheLordVader/PumpSteer/compare/6b77bdbe09af31603bc12695bc6bc92bbd4d1828...a1ab115bc551748f211f73d2fde67a430fef2871)

---

## Files in This Review Bundle

### 1. PumpSteer `3.1.0-beta.2`
- [Brief & Verification Summary](./beta2/00_REVIEW_PACKAGE_BETA2.md)
- [Diff vs `3.1.0-beta.1`](./beta2/beta2_vs_beta1.diff)

### 2. PumpSteer `3.2.0-beta.1`
- [ChatGPT Review Brief & Checksums](./v3.2.0-beta1/00_CHATGPT_REVIEW_BRIEF.md)
- [Full Verification & Resource Report (BM 0–BM 7)](./v3.2.0-beta1/01_VERIFICATION_AND_RESOURCE_REPORT.md)
- [Diff vs `3.1.0-beta.2`](./v3.2.0-beta1/v3.2.0-beta1_vs_v3.1.0-beta2.diff)
- [Diff vs `3.1.0-beta.1`](./v3.2.0-beta1/v3.2.0-beta1_vs_v3.1.0-beta1.diff)
- [SHA256 Checksums](./v3.2.0-beta1/CHECKSUMS.sha256)
- [Verification Script (sanitized)](./v3.2.0-beta1/run_v320_verification.py)
- [Verification Results JSON (sanitized)](./v3.2.0-beta1/v320_verification_results.json)

---

## Privacy & Integrity Statement

- All private installation telemetry datasets, real Home Assistant entity IDs, hostnames/paths, GPS coordinates, and credentials have been excluded or replaced with generic placeholders before publication.
- Every file under `custom_components/pumpsteer/*` and `docs/CHANGELOG.md` on both `fix/heps-v3.1.0-beta.2` (`6b77bdb`) and `feat/v3.2.0-beta.1` (`a1ab115`) matches the locally verified release candidates (`CHECKSUMS.sha256`).
- No merge to `main`, Git tags, GitHub Releases, upstream modifications, or production changes have been performed.
