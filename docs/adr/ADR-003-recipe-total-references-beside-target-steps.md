# ADR-003: Recipe-total references beside target steps

## Status

**Accepted**.

## Decision Metadata

* Date: 2026-12-24
* Deciders: PantryPilot product owner and maintainers

## Context and Problem Statement

The unreleased step-ingredient contract draft assigns recipe totals to inferred step portions. That creates complexity and can imply an amount that the recipe never states. The product goal is to help cooks find listed amounts beside the relevant instruction, without scrolling back to the ingredient list or implying that a full recipe total is consumed by one step.

The current application contains persistence scaffolding from merged PR #724, but no current application call site enqueues a proposal. The owner confirmed that there are no production proposal rows or released consumers. This ADR therefore treats the v1 contract as pre-release greenfield work.

## Decision Drivers

* Help cooks find listed amounts beside relevant steps.
* Avoid presenting a recipe total as an amount allocated to one step.
* Preserve source binding, deterministic validation, and owner approval.
* Avoid compatibility machinery for an unreleased draft.
* Bound request cost, latency, and dispatch growth as calls scale with non-empty steps.

## Considered Options

* Preserve allocation v1 and introduce a separate recipe-total contract.
* Replace the unreleased v1 draft in place and reserve version bumps for changes after first release.

## Decision Outcome

Chosen option: replace the unreleased v1 draft in place. Keep the existing contract and schema identifiers for the initial release; do not add a parallel version or compatibility path. Update the schema, examples, validator, generation, qualification, and documentation together. Mark ADR-002 superseded by this ADR while preserving its historical probe and design rationale.

After the first release, any change to contract fields, vocabulary, or rules requires a new contract version and a new ADR. This pre-release exception does not change that post-release rule.

### Consequences

* Good, because the greenfield implementation has one authoritative contract and avoids unused compatibility paths.
* Good, because each step can show the full listed amount as a reference without inferring an allocation.
* Bad, because the earlier v1 examples and P01-P04 qualification results do not validate this behavior; they remain historical evidence only.
* Bad, because the existing held-out set has been exposed and cannot be reused. Future qualification needs new owner-reviewed development references and a separately frozen held-out set.
* Bad, because each non-empty step triggers a provider request with repeated recipe context, increasing dispatch and input-token use.

### Confirmation

* Contract tests verify target-step identity, source-listed amount and unit, explicit recipe-total labeling, absent amounts, irrelevant ingredients, and rejection of split or invented amounts.
* Deterministic validation and owner review prevent unsupported or mislabeled numeric reminders from being displayed.
* Release qualification uses new reviewed references, the existing reviewed threshold with a newly defined denominator, zero tolerance for incorrect numeric reminders, separate ordinary and partial slices, and finite per-step run limits.

## Success Criteria

* On a newly frozen release set, each finalist reaches `10 * C >= 9 * len(E)` with non-empty eligible ordinary and partial slices and zero unsupported or allocation-implying numeric reminders.
* Every live run enforces its separately approved per-request and whole-run request, token, concurrency, timeout, and spend limits.
* Qualification reports include per-step latency and whole-run duration; no step request exceeds its approved timeout.
* Each non-empty target step receives one dispatch, and aggregate dispatch count is bounded by the configured finite run limit.
* Schema, validator, examples, and qualification references describe one contract before first release; post-release changes use a new version and ADR.

## Architecturally Significant Requirements

* Cost and latency measurements must be per-step and whole-run, with cache savings counted only when reported by the provider.
* Worker dispatch limits must remain finite as the number of non-empty steps grows.
* The schema, examples, validator, and qualification references must change together before initial release.
* Contract changes after first release require a new version and ADR.

## Proposed Flow

```mermaid
flowchart LR
    source["Full source snapshot"] --> prompt["Stable instructions and schema"]
    prompt --> target["Target-step selector last"]
    target --> model["One model request per non-empty step"]
    model --> validator["Deterministic source-bound validation"]
    validator --> review["Owner review"]
    review --> display["Recipe-total reference beside the step"]
```

## Pros and Cons of the Options

### Preserve v1 and add a separate contract

* Good, because existing examples and qualification evidence retain their original meaning.
* Good, because an already-deployed consumer could migrate deliberately.
* Bad, because the owner confirmed there are no released consumers or production proposal rows.
* Bad, because parallel contracts would add schema, validator, metadata, fixture, and migration paths for behavior that has not shipped.

### Replace the unreleased v1 draft in place

* Good, because it matches the greenfield boundary and avoids a compatibility path with no consumers.
* Good, because one contract can describe the product's intended behavior from its initial release.
* Bad, because prior examples and qualification results cannot establish quality for the replacement behavior.
* Bad, because if the greenfield boundary changes before release, this decision must be revisited before data is interpreted under the replacement.

## More Information

* [Issue #710](https://github.com/bostdiek/PantryPilot/issues/710) defines generation and qualification scope.
* [Issue #706](https://github.com/bostdiek/PantryPilot/issues/706) defines the parent feature outcome.
* [Issue #715](https://github.com/bostdiek/PantryPilot/issues/715) currently conflicts with displaying full recipe totals and requires a separate tracker update before consumer rollout.
* `docs/adr/ADR-002-step-ingredient-annotation-output-contract.md` records the historical allocation draft and probe.
* The repository's existing ADR convention uses `docs/adr/ADR-NNN-*.md` and a simple Markdown index; this record follows that convention rather than introducing a separate ADR catalog.

## Periodic Review

Revisit this decision before first release if a production proposal row or released consumer is discovered. Revisit after first release if contract evolution, request budgets, or user feedback challenge the recipe-total-reference behavior.
