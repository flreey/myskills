---
name: context-prune
disable-model-invocation: true
description: Use only when explicitly invoked to audit and shrink unstructured agent-facing text in a repository (AGENTS.md, CLAUDE.md, cursor rules, repo skills, and agent-referenced markdown docs), convert mechanically enforceable rules into code/types/lints/tests, and optionally prove remaining prose earns its context window via blinded ablation. NOT for authoring or bootstrapping a single new skill (use skill-forge), general product doc rewrites, or deleting human-only design docs.
---

# Context Prune

Manual-only skill: if the user did not explicitly invoke `context-prune`, stop immediately and do not run this workflow.

Replace unstructured agent-facing prose with executable code, types, lints, and tests; then prove empirically what remaining text earns its context window.

## Modes

- **Standard (default — Phases 1–2):** Inventory, classify, convert enforceable rules into automated checks, delete dead prose, shrink root instructions. Fast and high-ROI.
- **Full (Phases 1–4):** Runs Standard, then executes a blinded ablation eval ([references/ablation-protocol.md](references/ablation-protocol.md)) before keeping disputed or bulky remaining instructions/skills. Use when the user asks for full ablation, or when substantial irreducible prose remains after Phase 2.

## Boundaries

- **Enforce before deleting.** Never delete a mechanically enforceable rule from prose until the replacement type, lint, test, or CI check is implemented and verified failing-without / passing-with.
- **Protect human-facing docs.** Architecture notes, ADRs, PRDs, and onboarding specs exist for humans. Do not delete them just because an agent did not open them; instead, disconnect them from agent auto-loaded paths or root instruction pointers.
- **Staged authorization gates.** Treat these three write scopes as separate authorization boundaries:
  1. **Phase 2 repo edits** (adding lints/types/tests, changing CI, deleting dead prose, shrinking root instructions)
  2. **Phase 3 experiment execution** (writing probe test files, creating isolated condition snapshots/commits, and launching replicates)
  3. **Phase 4 final prune & hardening** (deleting prose that failed ablation and adding tests/lints for recurring failure modes)
  Proceed through a stage without re-asking only if existing explicit user authorization already covers that stage; otherwise stop at the gate (performing read-only design only beforehand), present exact evidence/targets, and wait for confirmation.
- **No prose patches for recurring failures.** When ablation or tests expose a recurring agent mistake, fix it with a test, type, or lint — not a new paragraph in `AGENTS.md`.

## Phase 1 — Inventory and Triage

Run the bundled read-only inventory script against the repository root (pass `--top 0` or `--json` so no file is truncated):

```bash
python3 <skill-dir>/scripts/inventory.py --root <repo-root> --top 0
```

Treat the script's `candidate_autoload_bytes` as **path-based candidate bytes** (excluding gitignored untracked files), not proven host injection size — verify actual host prompt/metadata injection separately when needed. Review any reported `symlinks`, `skipped_binary`, or `errors` before proceeding; **do not use an `incomplete: true` report as an exact pruning baseline** until unreadable paths are resolved or explicitly scoped out with the user.

Inspect every discovered file (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md`, `.cursorrules`, `.cursor/rules/**`, `.github/copilot-instructions.md`, repo `skills/**`, and markdown docs referenced by them). Break each file into concrete claims/rules and classify every claim into exactly one bucket:

| Bucket | Criterion | Action |
| --- | --- | --- |
| `restates-code` | Repeats folder layout, types, signatures, config defaults, or framework behavior already obvious from code | Delete |
| `enforceable` | Naming, import boundaries, schema invariants, forbidden patterns, formatting, required checks, or API contracts | Convert to lint / type / test / CI check, then delete prose |
| `human-doc` | Decision rationale, roadmap, human runbook, or spec meant for people rather than always-on agent context | Keep file; remove from agent auto-load / root-prompt references |
| `judgment` | Irreducible taste, tradeoff, domain constraint, or workflow boundary automation cannot catch | Candidate to keep (concise only), or test via Phase 3 ablation |

### Phase 1 Gate

Present a compact report before editing:
1. Total candidate bytes and path-based candidate auto-load bytes by category, plus any symlinks, skipped binaries, or unreadable paths.
2. Per-file / per-claim triage table (`file | bytes | bucket | proposed replacement or action`).
3. List of new lints/types/tests to add before pruning.
4. Recommendation on whether remaining `judgment` prose is small enough to stop after Phase 2, or large/disputed enough to warrant Phase 3–4 ablation.

Wait for user confirmation on Phase 2 edits (and mode choice) unless existing explicit user authorization already covers Phase 2 edits.

## Phase 2 — Enforce First, Then Prune

Execute strictly in this order:
1. **Add executable enforcement:** Implement each approved linter rule, compiler/type constraint, typed wrapper, or automated test. Run the project's test/lint suite and confirm the new check actually catches the violation it replaces.
2. **Delete dead prose:** Remove all `restates-code` claims and every `enforceable` rule whose check is now green.
3. **Decouple human docs:** Move human-only docs out of always-loaded rule paths or strip unnecessary eager-read directives from root instructions.
4. **Shrink root instructions:** Compress `AGENTS.md` / `CLAUDE.md` to only what automated checks cannot catch. Keep claims short, concrete, and non-overlapping.
5. **Re-run inventory:** Run `inventory.py --root <repo-root> --top 0` again and report exact before/after candidate bytes, candidate auto-load bytes saved, and every new executable check added.

If running in **Standard** mode, stop here and report results (plus whether any remaining text looks worth ablating later).

## Phases 3–4 — Blinded Ablation and Final Prune (Full Mode)

Read [references/ablation-protocol.md](references/ablation-protocol.md) and execute it in full:
1. **Read-only experiment design (before any Phase 3 writes):** Draft 1–2 representative real repo tasks, the objective rubric, the probe/stress test specification, and the **pre-registered prune rule**.
2. **Phase 3 Gate:** Unless existing explicit user authorization already covers Phase 3 experiment execution, present the read-only experiment design and wait for confirmation before writing probe scripts, creating condition snapshots/commits, or launching replicates.
3. Run isolated fresh replicates on standalone snapshots differing **only** in the text under test (`A` full current vs `B` domain-only vs `C` minimal root with 0 skills/extra docs), verified under the worker's actual permissions to have no sibling, source-repo, shared-git, or probe leakage.
4. Audit transcripts and host context logs for leaks and actual exposure across all channels (`opened`, `injected-full`, `partial-or-tool-exposed`, `metadata-exposed`, `confirmed-unexposed`, `unverified-exposure`), keeping manual-only skills and out-of-sample on-demand docs marked `not-evaluated`.
5. Grade **blinded** full change bundles (tracked diffs + all task-relevant untracked/ignored files + build/test artifact attachments; strip branch names, SHAs, paths, and identifying notes) using a separate judge model + automated probe tests.
6. Report the scorecard, complete exposure breakdown, and where extra text helped or hurt. Unless existing explicit user authorization already covers Phase 4 final prune & hardening, present the exact prune/hardening list and wait for confirmation; once authorized, delete everything failing the pre-registered prune rule and convert recurring failure modes into tests or lints.

## Red Flags — STOP

- Running this skill without explicit user invocation
- Using an `incomplete: true` inventory report as an exact pruning baseline
- Deleting an enforceable rule before its replacement lint/type/test exists and passes
- Deleting human architecture/PRD/ADR docs, manual-only skills, or out-of-sample on-demand docs solely because agents did not open them
- Writing probe scripts or creating experiment snapshots/commits before Phase 3 authorization
- Treating path-based candidate bytes as proven host context injection without verification
- Changing the prune threshold after seeing ablation scores
- Grading unblinded bundles, omitting untracked/task-output files from bundles, or letting the same session grade its own run
- Executing Phase 4 deletions without explicit authorization covering final deletion
- Adding new prose instructions to patch a failure mode that a test or lint could catch
