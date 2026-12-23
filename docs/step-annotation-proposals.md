# Step Annotation Proposals

Step annotation proposals hold model-generated ingredient amounts for each recipe step, waiting for the owner to review them. A proposal is only useful while the recipe still says what the model read. If the owner edits a step or changes a quantity after generation, an approved amount could end up next to text the model never saw. This document describes how the backend prevents that, and the protocol that the generation worker (#712), the review APIs (#711), and the post-save enqueue (#713) must follow.

The schema lives in `recipe_step_annotation_proposals` (`apps/backend/src/models/step_annotation_proposals.py`). The shared helpers live in `apps/backend/src/crud/step_annotation_proposals.py` and `apps/backend/src/crud/step_annotation_source.py`.

## Source Binding

Each proposal stores the exact source snapshot the model saw, and a fingerprint of it.

* **Snapshot.** `build_source_snapshot` produces the v1 contract shape: servings, the ordered ingredient list (`i1..iN`), and the ordered steps (`s1..sN`). Each ingredient carries its name, quantity, unit, prep, optional flag, and note. The snapshot never includes association row ids, so a save that replaces ingredient rows with identical content keeps the same fingerprint. The recipe API doesn't read or write ingredient notes, so replacing the ingredient list clears any legacy note. That's a real source change, and it supersedes proposals bound to the noted source.
* **Ingredient order.** `recipe_ingredients.position` stores the saved list order. The recipe API, the snapshot, and the `i1..iN` refs all follow it.
* **Preparation.** The snapshot, recipe responses, and edit payloads preserve explicitly empty preparation fields. Saved `size_unit` is used only when `size_descriptor` is absent or null.
* **Quantities and units.** The fingerprint uses the exact stored decimal, without an exponent or trailing zeros, so `0.750` and `0.75` match. Request floats are stored through `str()`, so `0.1` stays `0.1`. Requests reject infinite or NaN quantities. The edit form omits unchanged ingredient lists so metadata-only saves don't round stored decimals or rewrite units. When sending a changed list, it preserves the distinction between a saved blank and null unit.
* **Unrepresentable sources.** If a legacy row holds a quantity that can't be written, such as `Infinity`, the save still succeeds. Every current proposal for the recipe is superseded, and a warning is logged. `get_current_proposals` then returns a result with `source` set to `None` and no current rows.
* **Fingerprint.** `fingerprint_source_snapshot` hashes a domain-separated, canonical JSON encoding with SHA-256. It deliberately differs from the plain `snapshot_sha256` integrity hash in the contract examples.

A proposal is **current** when `superseded_at` is null and its fingerprint equals the recipe's live fingerprint. Supersession is permanent. If the owner restores the old content, the old row stays superseded, and a new proposal has to be generated.

## Status Model

`processing_status` tracks the job:

| Status       | Meaning                                                                     |
|--------------|-----------------------------------------------------------------------------|
| `queued`     | Waiting for a worker. `next_attempt_at` controls when it's eligible.        |
| `processing` | Claimed by a worker that holds `claim_token` until `lease_expires_at`.      |
| `completed`  | The payload is stored and can be reviewed.                                  |
| `failed`     | Generation gave up. `last_error_code` records why.                          |
| `cancelled`  | The source changed while the job was active, so the result can't be used.  |

`review_status` is `unreviewed`, `approved`, or `rejected`. A database check allows a reviewed status only on `completed` rows.

Two partial unique indexes enforce the invariants:

* `uq_step_annotation_proposals_active` allows one queued or processing, non-superseded row per recipe, fingerprint, contract version, prompt version, and model configuration version.
* `uq_step_annotation_proposals_current_approval` allows one non-superseded approval per recipe.

The full recipe-leading index supports recipe saves, deletion cascades, and the purge's lookup for newer proposals with the same source and configuration.

## Lock Order

Every transaction that changes a recipe's source, completes a proposal, or changes its review state takes the recipe row lock first (`lock_recipe_for_source_change`), then any proposal rows. One lock order means an edit and a completion serialize instead of deadlocking, and each sees the other's committed result.

* **Recipe update.** `update_recipe` loads the recipe with `FOR UPDATE`, so it takes the lock before it changes anything and applies the edit to the latest committed state, then calls `sync_recipe_source_binding` before commit. Locking first keeps an update and a delete from deadlocking on the ingredient rows. If embedding inputs changed, the save clears the old vector and context in the same transaction. The refresh runs after commit without holding a lock and stores its result only if the inputs are still current. If interrupted, the missing embedding is eligible for backfill.
* **Recipe create.** `create_recipe` binds without the lock, because no other transaction can see the new row until commit.
* **Embedding backfill.** Backfill uses the same locked input check as the edit refresh. It skips results for changed or deleted recipes and leaves still-missing embeddings eligible for the next run.
* **Recipe delete.** `delete_recipe` locks the recipe row before deleting it.

Claims, retries, failure marking, and the retention purge touch only proposal rows and don't change the source, so they lock only those rows. The purge skips rows that a save has locked. Workers hold no lock during provider I/O.

## Invalidation

`sync_recipe_source_binding` runs in the same transaction as every recipe save. It loads the live source after all changes are flushed, then supersedes every non-superseded row whose fingerprint differs. Rows that were `queued` or `processing` also become `cancelled`. Metadata-only edits, such as the title or description, don't change the fingerprint and leave proposals current.

## Sequences for Later Work

### Enqueue (#713)

1. In the locked save transaction, `sync_recipe_source_binding` returns the live `CurrentSource`.
2. Call `enqueue_pending_proposal` with the recipe owner's id, that source, and the current `ProposalVersions`. It verifies ownership under the recipe lock and inserts with `ON CONFLICT DO NOTHING` against the active index, so concurrent saves return the same row. If a worker marks that row failed before it's read back, the insert is retried.
3. Extend the shared `_bind_saved_recipe_source` helper in `api/v1/recipes.py` rather than adding a second save hook.

### Claim and Completion (#712)

1. Claim in a short transaction: select a ready `queued` row with `FOR UPDATE SKIP LOCKED`, then set `processing`, a fresh `claim_token`, `claimed_at`, and `lease_expires_at`, and commit. Never hold a transaction open across provider calls.
2. Generate from the stored `source_snapshot`, not from a fresh recipe read.
3. In a new transaction, call `complete_proposal_if_current` with the claim token and payload. It locks the recipe, then the proposal, and returns one of these outcomes:
   * `completed`: the claim and the fingerprint both still hold. The payload is stored, and the claim is cleared.
   * `stale`: the source changed. The row is cancelled and superseded, and the payload is discarded.
   * `lost_claim`: another worker owns the row, or it's no longer processing.
   * `missing`: the proposal or its recipe was deleted.
4. Commit after `completed` or `stale`. For other outcomes, there's nothing to commit.

Retry budgets, lease length, and reclaiming expired leases belong to #712. The `attempt_count`, `next_attempt_at`, `claimed_at`, `lease_expires_at`, and `last_error_code` columns are already provisioned.

### Review and Approval (#711)

1. Take the recipe lock, then call `get_current_proposals` with the caller's user id. It returns `None` for recipes the caller doesn't own, and otherwise returns the current approved row and the latest current row. When the saved source can't be snapshotted, `source` is `None` and both rows are `None`.
2. Only approve a `completed` row that's still current.
3. In the same locked transaction, supersede the prior current approval before setting the new row to `approved`. `uq_step_annotation_proposals_current_approval` rejects a second current approval, so skipping this step fails at commit.
4. Rejection sets `review_status = 'rejected'` and leaves the row available as history.

Display code should treat only `get_current_proposals` results as authoritative. It takes a shared recipe lock, so a display read waits for an in-flight save and never mixes two revisions. A stale approval must never be shown against the current steps.

## Deletion, Retention, and Downgrade

* **Deletion.** Proposal rows cascade when their recipe or owning user is deleted. Completion of a deleted proposal returns `missing`.
* **Retention.** The `cleanup_step_annotation_proposals` job runs daily at 03:30 UTC with a 30-day cutoff. It deletes rows superseded before the cutoff and `failed` or `cancelled` rows last updated before it.
  * For each recipe, source fingerprint, contract, prompt, and model configuration, the newest non-superseded completed, unreviewed proposal is kept. Older repeats in that group are deleted only if last updated before the cutoff. Queued or processing jobs do not count as newer completions.
  * Current approvals and rejections are kept, regardless of age. The enqueue policy in #713 can use those decisions and the retained completion to avoid automatically regenerating an unchanged proposal.
* **Downgrade.** Downgrading below revision `20261222_24` drops the proposal table and `recipe_ingredients.position`. All proposal history is permanently lost, and ingredient order falls back to the database's unspecified order.
