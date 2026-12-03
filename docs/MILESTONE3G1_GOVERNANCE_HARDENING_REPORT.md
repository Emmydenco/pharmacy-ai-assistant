# Milestone 3G.1 — Governance Hardening Implementation Report

**Date:** 11 November 2026  
**Status:** Implementation changes added; verification pending  
**Data scope:** Synthetic fixtures only

## Objective

Connect source capabilities to the normal chat path and evidence-validation boundary, preserve strict release provenance and approval scope, and add synthetic regression coverage without retrieving or ingesting external medication data.

## Changes made

- `backend/knowledge/service.py` now selects an evidence capability for each ordinary question and passes it to retrieval. Clinical medication evidence is the default; explicit product identity, Nigerian product status, pharmacy-practice, and public-health-policy phrases select their narrower capability.
- `backend/knowledge/retrieval.py` now requires the chunk capability to match the requested capability exactly. A chunk with missing capability metadata cannot pass a capability-scoped retrieval request.
- `backend/knowledge/validation.py` now checks the required capability on every passage, verifies that the registered source is currently approved for that capability, checks release-scoped document/file/field approval, and requires citation capability and release/file/field provenance to match the evidence chunk.
- `backend/knowledge/models.py` now checks that release manifest and approved file/field lists agree with the exact scope approval. Release rollback identity now includes dataset, TRUD item, release number/week/date, archive filename, and checksum.
- `tests/helpers.py` now attaches an explicit synthetic source and capability to the API-path knowledge fixture. Tests that exercise retrieval can choose a synthetic capability.
- `tests/test_milestone3g1.py` adds synthetic tests for capability routing, terminology-only clinical/regulatory abstention, capability tampering, source status change, unresolved-field rejection, citation provenance, and rollback isolation across releases.
- `TODO.md` and `PROJECT_HANDOVER.md` record that implementation is in progress and verification is pending.

## Governance behavior

The runtime now requests a capability before retrieval and checks it again immediately before provider generation. A source must both declare the capability and remain approved for indexing. Terminology-only evidence cannot satisfy the clinical or Nigerian product-status requests covered by the regression cases. Release-scoped evidence is checked against the registered document’s release identity and file/field approval; citations must preserve the same provenance.

The capability router is deterministic phrase matching, not a clinical classifier. It defaults to clinical evidence and has limited explicit routes for regulatory, professional-practice, public-health-policy, and product-identity language. Ambiguous or mixed-authority questions may still need a richer multi-capability design before this is used with real content.

The ingestion interface accepts structured packages and release metadata; it does not download or inspect an archive. The stored archive checksum is therefore metadata supplied to the package boundary, not a digest computed from a retrieved archive in this milestone.

## Verification

- **Pytest:** not run. `python -m pytest -q` could not launch because the available `python.exe` Windows app alias is inaccessible. No packages were installed.
- **Compilation:** not run because a Python interpreter was unavailable.
- **Git status and diff checks:** not run because Git is unavailable in the environment. The checkout metadata previously identified branch `master` and HEAD `fc48fbdc4c8dbc17ead8aa086cd42f216f5e6754`; the working-tree state cannot be confirmed.
- **Manual source review:** performed for the changed service, retrieval, validation, models, fixtures, and new test module. This is not a substitute for executing the tests.

## Security and data-use statement

No external website or dataset was accessed. No NHS dm+d/TRUD data was retrieved or ingested. No credentials or environment variables were used or changed. No live Cloudflare inference was performed. All new fixtures use synthetic identifiers and content.

## Remaining work

Milestone 3G.1 is **not verified or complete** until the new and existing test suites pass, Python compilation succeeds, and a Git diff/status review confirms the complete change set. The project remains an unvalidated prototype with no approved real clinical medication corpus and is not ready for patient use.

**Recommended next step:** run the tests, compilation, and diff review in an environment with the project’s existing Python dependencies and Git available. Then review any failures and update this report before considering the milestone complete.
