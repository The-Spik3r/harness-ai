---
id: STORY-015
prd: PRD-024
slug: docs-and-roadmap
title: "Docs: Semantic matching subsection, deployment notes, .env.example, roadmap and README"
type: technical
priority: medium
complexity: small
phase: "4 - Evaluate, report, document"
status: todo
labels: [docs]
epic_branch: epic/PRD-024-semantic-duplicates
plan: null
report: null
commit: null
depends_on: [STORY-010, STORY-011, STORY-012, STORY-013, STORY-014]
blocks: []
skills: []
created: 2026-12-19
updated: 2026-12-19
---

# STORY-015: Docs: Semantic matching subsection, deployment notes, .env.example, roadmap and README

## Description

As an operator and an admin, I want the feature, its limits and its costs documented where I already look, so that I can turn it on knowingly and know what it does not protect against.

## Acceptance Criteria

- [ ] Given `docs/features.md` *Duplicate detection scope*, when updated, then a *Semantic matching* subsection covers the modes and rollout (off → shadow → enforce), the three populations it can catch (PRD 6.2), the veto classes, the `code` profile exclusion, what it is not a defence against (T1), the response shapes and `/v1` code, retention of embeddings, the shadow report, and the measured latency figures (from STORY-014) in the style of the usage-limit figures
- [ ] Given `docs/deployment.md`, when updated, then it records the image-size delta, the CPU note (one intra-op thread per inference), the baked model and `DUPLICATE_SEMANTIC_MODEL_DIR`, and the fetch script for non-Docker runs
- [ ] Given `.env.example`, when updated, then it lists all seven semantic settings with their defaults and one-line notes
- [ ] Given `docs/roadmap.md` and `README.md`, when updated, then semantic duplicate detection moves from Planned to Shipped (opt-in, off by default) and the PRD-024 "draft" wording is gone
- [ ] Given the PRD, when the story completes, then its `status` is `done`, and any docs test (grep `tests/` for one that checks docs, e.g. rule counts or roadmap links) passes

## Technical Notes

- Read the docs sections you change, not whole files. Match the docs' voice: plain, measured claims, no figure that was not measured.
- Mark the PRD `status: done` here (the last story); regenerate the index.
- Orchestrator decision (STORY-012): the full-corpus eval raised the shipped `DUPLICATE_SEMANTIC_THRESHOLD` from 0.95 to **0.98** (precision 1.00, 0 of 145 hard negatives held; paraphrase recall 0.4625 overall, chat 0.361, code 0.789). `DUPLICATE_SEMANTIC_THRESHOLD_CODE` stays unset, so `code` inherits 0.98; the spike's "0.97 for code" advice is obsolete. OD4 was not needed. Publish the recall cost honestly, with the sweep table from the STORY-012 report. Document the eval command `pytest tests/test_semantic_eval.py -m semantic_eval -s` (or `--run-semantic-eval`) in `docs/testing.md`. SPIKE.md and STORY-003 keep 0.95/0.97 as history.
- Orchestrator decision (STORY-008/013): PRD 6.5's table must name `below` rows too (they carry `semantic_match_id`/`semantic_similarity`). The shadow report is `scripts/semantic_shadow_report.py` (counts one row per request); document it in the operations docs.
- Latency and image-size figures come from the STORY-014 report; publish only what it measured, labelled with the machine.

## Dependencies

- **Blocked by**: STORY-010, STORY-011, STORY-012, STORY-013, STORY-014
- **Blocks**: None

## PRD Reference

Source: [`PRD-024/PRD.md`](../../PRDs/PRD-024-semantic-duplicates/PRD.md) — Sections 4 (Documentation), 11, user story 7
