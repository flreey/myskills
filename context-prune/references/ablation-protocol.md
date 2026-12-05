# Blinded Ablation Protocol (Phases 3–4)

Use this protocol only after Phase 2 has already moved mechanically enforceable rules into code, types, lints, and tests. Do not waste ablation budget testing prose that belongs in a linter.

## 1. Read-Only Design: Tasks, Rubric, Probe Spec, and Prune Rule

Complete this entire section **read-only** before writing any probe file, creating condition snapshots/commits, or running replicates.

### 1a. Tasks, Rubric, and Probe Spec

Select **1–2 representative real tasks** from the repository (recent real features, bug fixes, or migrations — never toy prompts that mirror the wording of a rule file).

For each task, specify in prose before writing any files:
- **Exact task prompt:** Identical word-for-word across every condition. Must NOT hint at any instruction file, skill, or internal convention.
- **Objective rubric (0–10 or 0–100):** Concrete, binary-checkable criteria wherever possible (correctness, edge-case handling, API/invariant compliance, regression safety, minimal diff cleanliness).
- **Automated probe / stress test plan:** Exact invariants, failure cases, and build/artifact checks to run after each replicate finishes (the executable probe scripts will be created outside the replicate's accessible scope only after the Phase 3 Gate).

### 1b. Pre-Register the Prune Rule

Freeze the decision rule **before** launching replicate 1 and record it in the audit report header.

Default pre-registered prune rule (adjust thresholds with the user beforehand if needed):
- **Score gate:** Drop the larger text set unless its **median score beats the smaller set by at least 2 points** (on a 0–10 or equivalent scaled rubric) **AND** it introduces zero new automated probe failures.
- **Zero-exposure gate:** A standalone always-on/auto-discoverable doc or skill is auto-eligible for pruning only when **all relevant exposure channels** (file reads, full/partial system or developer prompt injection, metadata/catalog listings, and skill/doc tool return payloads) are verifiable and confirm **zero exposure** (`confirmed-unexposed`) across all Condition A replicates. If any channel cannot be inspected, mark `unverified-exposure` and decide solely via the A/B/C score gate.
- **Manual-only & out-of-sample exclusion:** Explicitly manual-only skills (e.g. `disable-model-invocation: true` or `allow_implicit_invocation: false`) and on-demand domain docs outside the chosen task sample are **excluded** from both the zero-exposure gate and A/B/C set elimination. Mark them `not-evaluated` unless you run a dedicated task covering their workflow.

Never loosen or reinterpret the prune rule after viewing results.

### 1c. Phase 3 Authorization Gate

Unless existing explicit user authorization already covers Phase 3 experiment execution, **stop here**, present the task prompts, rubric, probe spec, and pre-registered prune rule, and wait for user confirmation before writing probe scripts, creating condition snapshots/commits, or launching replicates.

## 2. Build Truly Isolated Experimental Conditions

Prepare 3 clean condition snapshots (`A`, `B`, `C`) built on top of the **verified Phase 2 state** that differ **ONLY** in the unstructured agent-facing text under test. Application code, dependencies, lints, and existing tests must be byte-for-byte identical.

| Condition | Included Agent-Facing Text |
| --- | --- |
| **A (Full)** | Full current remaining instructions, rules, skills, and agent-referenced docs |
| **B (Domain-only)** | Domain-specific irreducible judgment calls only (drop generic workflow prose, redundant skills, secondary docs) |
| **C (Minimal)** | Minimal root instructions only (0 skills, 0 extra docs — bare repo essentials such as build/test entrypoints if not auto-discoverable) |

### Isolation Requirements

Do **NOT** use ordinary `git worktree` checkouts directly for replicates (linked worktrees share `.git` common-dir and leak sibling paths/refs), and do **NOT** rely on `git archive` without checking `.gitattributes` (`export-ignore` / `export-subst` can silently alter snapshot files).

Instead, run **3 fresh isolated replicates per condition** (e.g., 3 × 3 = 9 isolated runs per task) with:
- **Exact standalone snapshot per replicate:** Create each replicate directory from the verified Phase 2 tree plus its condition's text set (e.g. direct copy of tracked/Phase-2 files excluding `.git`, followed by `git init` and a single clean baseline commit). Before launching, verify programmatically that:
  1. Each snapshot contains all verified Phase 2 changes.
  2. The non-experimental file list and file SHA-256 hashes are byte-for-byte identical across Conditions A, B, and C.
- **Real execution-boundary check:** Run a negative probe **under the exact same runtime/sandbox permissions as the worker** to verify the worker cannot read the source repository, sibling replicate directories, other condition commits/refs, or grading rubric/probe files. If the host environment cannot enforce filesystem boundaries outside the working dir, record that limitation explicitly and do not claim hard filesystem isolation.
- **Uniform host context:** Verify and freeze global/user-level instructions and globally installed skills across all conditions (either disabled or kept strictly identical across A/B/C, and recorded in the report).
- **Identical worker setup:** Same worker model, options, and fresh zero-history session for every replicate.
- If the user explicitly requests a lower-cost screen first, you may run 2 replicates per condition and expand to 3 whenever medians fall within 2 points of the threshold — state this before starting.

## 3. Audit Transcripts and Exposure for Leaks

Before grading, inspect every replicate's execution transcript/tool log and host prompt metadata, and classify every tested file across all exposure channels:
- `opened`: explicitly read via file-read or shell tools
- `injected-full`: passively loaded in full into system/developer context
- `partial-or-tool-exposed`: excerpt/snippet injected into context, or body returned indirectly by a skill/search/doc tool
- `metadata-exposed`: only title, path, or description/trigger catalog injected
- `confirmed-unexposed`: all relevant channels were auditable and showed zero exposure
- `unverified-exposure`: one or more host channels could not be audited completely
- `not-evaluated`: manual-only skill or out-of-sample on-demand doc excluded from this task's ablation

**Leak check:** Flag any replicate that accessed the source repo, another condition's files/refs, or grading probes/rubric, or benefited from an accidental prompt hint. Invalidate and re-run leaked replicates cleanly.

## 4. Blinded Grading

Prepare one anonymized artifact bundle per replicate (`bundle-01`, `bundle-02`, ... with a randomized mapping kept separate from the judge):
- **Manifest-first capture of all task changes:** Before generating the diff, enumerate **every** modified tracked file, untracked file, and task-relevant gitignored file in the replicate's final workspace (excluding only unrelated caches/dependencies such as `node_modules`, `.venv`, build caches). Exclude edits to the tested doc files if any.
- **Include in each bundle:**
  1. Complete unified text patch covering all modified tracked files and all task-relevant new text files (force-including task-relevant gitignored text files rather than relying on plain `git add -N`, which skips ignored files).
  2. Anonymized attachments/summaries for task-relevant build, test, or binary artifacts that cannot be represented in a text patch (verify every file on the manifest appears in either the patch or attachments).
  3. Automated probe test results executed against the exact final replicate workspace.
- **Strip:** Branch names, commit SHAs, directory paths, condition labels (`A`/`B`/`C`), transcript prose explaining which rule was followed, and any notes that reveal the condition.

Grade every bundle with:
1. **Automated probe tests** (deterministic pass/fail counts).
2. **A separate judge model** (distinct session, preferably a different model/provider from the worker, with zero knowledge of the mapping) scoring strictly against the pre-registered rubric.

Unblind only after all bundles are scored.

## 5. Scorecard, Authorization, and Final Prune

Report the unblinded results in a single concise scorecard:

```markdown
### Pre-Registered Prune Rule
<exact rule recorded before run>

### Host Context & Isolation Controls
<global instructions/skills state across A/B/C + snapshot hash parity + worker-permission negative check result>

### Scorecard (Task: <name>)
| Condition | Candidate Text Bytes | Rep 1 | Rep 2 | Rep 3 | Median | Probe Pass | Verdict |
| --- | ---: | ---: | ---: | ---: | ---: | --- | --- |
| A (Full) | ... | ... | ... | ... | ... | x/y | ... |
| B (Domain-only) | ... | ... | ... | ... | ... | x/y | ... |
| C (Minimal) | ... | ... | ... | ... | ... | x/y | ... |
```

Include three explicit sections after the table:
1. **Complete exposure audit:** Exact paths and byte counts grouped across **all** observed statuses (`opened`, `injected-full`, `partial-or-tool-exposed`, `metadata-exposed`, `confirmed-unexposed`, `unverified-exposure`, `not-evaluated`).
2. **Where extra text helped vs hurt:** Concrete evidence (bundle IDs + behaviors) showing where prose improved outcomes, had zero effect, or caused over-engineering/regressions/distraction.
3. **Final prune & hardening plan / actions:**
   - List every agent-facing file/section to delete (failing the pre-registered prune rule), every human-facing doc to detach from agent paths, every `not-evaluated` manual/out-of-sample item kept untouched, and every recurring failure mode (observed in ≥ 2 replicates across any condition) to convert into an automated test, type constraint, or lint rule — **never** a new prose patch.
   - Unless existing explicit user authorization already covers Phase 4 final prune & hardening, **stop here and wait for confirmation** before modifying the repository.
   - Once authorized, execute the deletions and new tests/lints, re-run `inventory.py --root <repo-root> --top 0`, and report final candidate byte reduction.
