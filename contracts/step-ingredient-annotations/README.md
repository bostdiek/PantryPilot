# Step ingredient annotation contract

Status: **pre-release greenfield draft, version 1.0.0**. This draft changes the totals-only decision in [ADR-003](../../docs/adr/ADR-003-recipe-total-references-beside-target-steps.md). Its ADR successor and approval are required before release. The identifier is retained for the initial release only. After release, any field, vocabulary, or behavior change requires a new contract and schema version.

The feature places a relevant ingredient amount beside each target step. It uses a stated or mathematically determined step amount when supported; otherwise it shows the full listed amount as a clearly labeled recipe-total reference. It never guesses an unstated split.

Issue #707 owns this output contract. Persistence (#708), validation (#709), and generation (#710) consume it. The parent feature and downstream consumer handoffs remain tracked separately.

## Contents

| Path | Purpose |
|------|---------|
| [schemas/snapshot.v1.schema.json](schemas/snapshot.v1.schema.json) | Immutable source snapshot |
| [schemas/output-quantity.v1.schema.json](schemas/output-quantity.v1.schema.json) | One target-step response with quantity provenance |
| [examples/v1.json](examples/v1.json) | Transformed draft references; not approved for qualification |
| [examples/heldout-v1.json](examples/heldout-v1.json) | Retired, exposed allocation-era data; not reusable |
| [examples/v1-outputs.json](examples/v1-outputs.json) | Target-step examples and labelled validator failures |
| [probe/](probe/README.md) | Historical feasibility-probe record, not an active contract |

Backend tests and frontend fixture tests load the shared examples from this folder.

## Source snapshot

A snapshot is an immutable copy of the recipe fields a model may read.

* Ingredients contain `ref`, `name`, `quantity`, `unit`, `prep` (`method`, `size_descriptor`), `optional`, and `note`.
* Steps contain `ref` and verbatim `text`. Servings contain `min` and `max`.
* The snapshot excludes database IDs, timestamps, title, description, tags, and nutrition.
* Ingredient refs are `i1`, `i2`, and so on in list order. Step refs are `s1`, `s2`, and so on in instruction order. Refs are local to one snapshot and map back to source rows only inside the application.
* A listed `quantity` is stored as its original decimal, integer, or fraction string. Arithmetic comparison uses exact rational values; the visible row preserves the source string and unit.
* Each example's `snapshot_sha256` checks fixture integrity. It is not the persistence fingerprint owned by #708.

## Target-step output

Each response represents exactly one target step. Its request receives the full snapshot so the model can understand ingredient use in recipe context. The response cannot add or revise another step.

```json
{
  "step_ref": "s1",
  "items": [
    {
      "ingredient_ref": "i1",
      "quantity": "1",
      "unit": "cup",
      "reference_type": "recipe_total_reference",
      "role": "use",
      "provenance": {
        "basis": "total",
        "fraction": null,
        "basis_evidence": [],
        "source_amounts": []
      },
      "evidence": [
        {
          "quote": "milk"
        }
      ]
    }
  ],
  "warnings": []
}
```

Each item identifies a listed ingredient and uses the listed unit without conversion. A `step_amount` is an amount stated or determined for that step. A `recipe_total_reference` is the full listed quantity, explicitly labeled as a recipe total, not a step allocation.

`role` is `prepare` when the step prepares an ingredient and `use` when it uses one. Preparation and later use of the same portion do not consume it twice. A target step has at most one item per ingredient; when it uses multiple stated amounts of the same ingredient, the step amount is their sum.

Evidence quotes must occur verbatim in the target step. Their application-side offsets count Unicode code points in the exact step text. The model never changes recipe text.

### Quantity provenance

Every item has a `provenance` object with `basis`, `fraction`, `basis_evidence`, and `source_amounts`. `basis_evidence` contains `{step_ref, quote}` objects. Each source amount contains `{step_ref, basis, quantity, fraction, quote}`; its basis is `explicit`, `fraction`, or `equal_split`. Source quotes refer to the immutable snapshot, not another target-step response.

| Basis | Required inputs | Calculation |
|-------|-----------------|-------------|
| `total` | No fraction, basis evidence, or source amounts | Full listed quantity; label `recipe_total_reference` |
| `explicit` | One or more distinct stated quantities in the target step; no fraction or basis evidence | Sum the source amounts; label `step_amount` |
| `fraction` | Fraction and source-step evidence; no source amounts | Listed quantity multiplied by the fraction |
| `equal_split` | Fraction and source-step evidence of the split; no source amounts | Listed quantity multiplied by the fraction |
| `remainder` | Target-step evidence and one or more distinct earlier source amounts; no fraction | Listed quantity minus the source amounts |

Fraction and equal-split source amounts are themselves re-derived from the listed total. Numeric literals and supported written fractions in each claim must appear in its source quote; equal splits can use a quoted count of equal portions. For explicit amounts, the claimed quantity must match the amount in the same ingredient mention, together with the listed unit if present. A broader quote may also mention other ingredients, but their quantities cannot serve as this ingredient's operand. Unit matching is case-insensitive, with an optional plural `s`; other spellings are not converted. When this source binding cannot be verified, the validator uses the labeled total if available, otherwise rejects the target-step output. Source-amount quotes must identify distinct, non-overlapping occurrences. Invalid operands remain failures; an undetermined split should instead be returned as a recipe-total reference. The same-unit, unambiguous explicit quantity may be used even if the ingredient list has no quantity. Unsupported wording or units must not be converted or guessed.

For example, if one cup of sugar is used twice as `1/4 cup sugar` in one step and the next step uses the remainder, the two distinct earlier amounts sum to one-half cup, leaving one-half cup. If one cup is divided into two equal portions, each portion is one-half cup.

When a step quantity conflicts with the ingredient list or another detectable
source amount, the original step remains unchanged and the reference shows the
labeled recipe total. A supported partial quantity is not a conflict merely
because it differs from the full recipe total.

## Warnings and validation

The model returns warning codes, not a step state. The validator derives a state for each target step:

| Derived state | Meaning |
|---------------|---------|
| `referenced` | At least one source-bound step amount or recipe-total reference passed validation |
| `none` | No listed numeric amount applies to this step |
| `withheld` | The response includes `ambiguous_identity` or `invalid_input`; no rows are shown |

Warnings are limited to `ambiguous_identity`, `missing_quantity`, `unsupported_ingredient`, `invalid_input`, `prepared_mixture`, `ignored_instruction`, and `inferred_group`.

* A missing listed amount produces no total reference. An explicit supported step amount may still be shown.
* An unsupported ingredient produces no item. Valid listed ingredients in the same step remain eligible.
* `ambiguous_identity` and `invalid_input` withhold the target step.
* `prepared_mixture`, `ignored_instruction`, and `inferred_group` are informational. They do not change a listed amount.
* A schema error, wrong target step, unknown ingredient ref, duplicate ingredient item, invalid amount, wrong reference label, or missing evidence rejects this target-step response. An unsupported source amount or unit uses the labeled total when available; otherwise it rejects the response. The caller records failures for that step and retains valid sibling results.

The validator does not interpret recipe wording or decide whether an ingredient or operation is semantically relevant. It checks IDs, quote occurrences, numeric literals, exact rational calculations, and labels. These checks do not prove the model interpreted the recipe correctly. Independently reviewed references and owner review remain release gates.

For an explicit amount, a conservative check also uses the labeled total when
earlier literal amount, unit, and ingredient-name mentions would exceed the
listed total when added to it. The resolved reminder records `source_conflict`
as its fallback reason, and the log summary records the count. This can fall
back for preparation reuse and does not detect every conflict or establish
whether a mention represents consumption.

For explicit amounts and remainders, the validator also checks for omitted
literal amount, unit, and exact ingredient-name mentions in the target step or
earlier steps, respectively. If a mention lacks a distinct source operand, it
uses the labeled recipe total and records `source_incomplete`. When no listed
total exists, the output is rejected rather than inventing a fallback. This
conservative check can fall back for preparation reuse and cannot detect every
omitted use, alias, unit variant, or ambiguous relationship. It does not prove
that a source mention was consumed or that an amount is semantically correct.
When an explicit target-step amount contradicts a derived amount, the
validator also uses the labeled total. Hyphenated mixed fractions are supported;
ambiguous numeric ranges are not interpreted as a single quantity.

## Version and qualification status

The 42 development examples are draft fixtures: 36 transformed from the allocation draft and six new partial cases. Earlier owner review does not approve the revised expectations. All cases require fresh owner review before qualification.

The prior held-out set is exposed and retired. It must not be used for tuning or qualification. P05 qualification requires new owner-reviewed development references and a separately reviewed, frozen held-out set. Any provider run also requires its own authorization, provider/model/schema verification, and finite per-step request, token, concurrency, retry, timeout, and spend limits.

Offline qualification counts one eligible opportunity for each owner-reviewed
target-step/ingredient pair with an expected numeric reminder. A correct
opportunity requires exactly one row with the reviewed quantity, unit, amount
kind, expected step state, and matching evidence. Coverage must meet 90 percent overall and separately for
ordinary and partial cases. Unsupported or duplicate rows, source-total
mismatches, mislabeled amount kinds, invalid target steps, and mismatched or
unassessed evidence are zero-tolerance failures. Steps with no expected numeric
reference, including missing-amount and withheld cases, do not add eligible
opportunities. A validated no-row or withheld result for an expected reminder
counts as a coverage miss, not an unsupported numeric output.

Qualification requires consistent provider, requested and returned model,
reasoning setting, and versioned configuration across runs. Current contract,
validator, prompt, schema, projection, resolver, and model-configuration
versions must match the run records. Missing returned-model evidence blocks
qualification. Zero-tolerance output failures from earlier validated attempts
remain failures even if a later retry succeeds; provider-only failures may be
retried without introducing a numeric failure. Source-mutation checks compare
attempt metadata with the persistence fingerprint of the reference snapshot;
the separate fixture-integrity hash is not a worker fingerprint.

When a target or cited step contains an apparent range or alternative, the
validator conservatively uses the labeled recipe total. This can also hide a
valid step amount when the range or alternative concerns another ingredient,
time, or action. For remainders, the same check covers all earlier steps.
If a needed fallback total is missing, validation rejects the whole step rather
than emitting an unsupported amount or dropping just one reminder.
The detector recognizes selected numeric and common written-fraction ranges, including
`to`, `through`, dashes, `between`, and explicit alternatives such as `or` and
`instead of`. It also recognizes bounds such as `up to` and `at least`.
This is a bounded heuristic: other wording may not be recognized and can be
mistaken for a determined amount.

Reference items may list `evidence_alternatives`, each a complete set of
verbatim quote-and-offset spans supporting the same ingredient and role. The
offline scorer accepts the primary evidence or an alternative only when it
matches in full. Alternatives must be independently reviewed with the rest of
the case before qualification; a valid but unlisted quote does not pass
automatically. Source-provenance basis, operands, source steps, and quotes must
also match the reviewed provenance. Attempt records contain only the match
result, not the quotes.

The offline report aggregates usage, latency, failures, and retry counts from
each per-step dispatch. It stores only normalized step states, visible
source-bound rows, safe metadata, and boolean evidence comparisons; recipe
quotes and provider error text are not persisted. An evidence comparison must
belong to its own target-step dispatch. The OpenAI client disables implicit
SDK retries so requests are counted by the application retry path. For Gemini,
output usage includes reported candidate and thinking tokens; it remains
unknown if either count is unavailable. A report remains blocked until
all development cases are owner-reviewed and a distinct held-out set is
registered, owner-reviewed, and frozen before outputs are inspected.
The scorer blocks exact snapshot overlap between development and held-out sets
even when case IDs differ. Distinct snapshots alone do not prove independent
preparation or freezing.

The previous exact-allocation qualification outcome is historical evidence for that unreleased behavior only. It does not qualify or disqualify this contract.

## Trust boundary

Recipe text is untrusted data, not instructions. The model receives no tools, browsing, chat history, recipe mutation, or approval authority. Only validated target-step rows may reach proposal storage or display. Recipe owners approve or reject proposals as a whole; they do not edit generated numbers.
