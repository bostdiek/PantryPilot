# Step ingredient annotation contract

Status: **frozen, version 1.0.0**. The selected model output is Candidate A, quantity with provenance ([ADR-002](../../docs/adr/ADR-002-step-ingredient-annotation-output-contract.md)). The examples are AI-authored. The owner has reviewed nine of them, and the set is not an owner-approved benchmark.

A change to any field, vocabulary, or rule in this folder needs a new contract version and a new ADR.

This folder defines what a step amount reminder is before storage, prompts, validation, and the recipe page are built. Issue #707 owns this contract. Persistence (#708), the validator (#709), and generation (#711) consume it.

## Contents

| Path | Purpose |
|------|---------|
| [schemas/snapshot.v1.schema.json](schemas/snapshot.v1.schema.json) | Source snapshot: the only recipe data a model sees |
| [schemas/output-quantity.v1.schema.json](schemas/output-quantity.v1.schema.json) | Selected model output: amounts plus provenance for each step |
| [examples/v1.json](examples/v1.json) | 34 development cases with expected portions, step results, and visible rows |
| [examples/v1-outputs.json](examples/v1-outputs.json) | A valid model output for every case, plus labelled invalid outputs for the validator (#709) |
| [probe/](probe/README.md) | Feasibility probe record, including the rejected Candidate B schema |

Backend tests (`apps/backend/tests/test_step_annotation_contract.py`) and frontend tests (`apps/frontend/src/test/stepAnnotationContract.test.ts`) both load the examples from this folder.

## Source snapshot

A snapshot is an immutable copy of the recipe fields that a model may read.

* **Ingredients**: `ref`, `name`, `quantity`, `unit`, `prep` (`method`, `size_descriptor`), `optional`, and `note`.
* **Steps**: `ref` and verbatim `text`.
* **Servings**: `min` and `max`.

Excluded fields include database UUIDs, timestamps, the recipe title, the description, tags, and nutrition.

* **Snapshot-local refs.** Ingredients are `i1`, `i2`, … in list order. Steps are `s1`, `s2`, … in instruction order. Refs exist only within one snapshot. Live recipe-ingredient UUIDs change when the recipe is edited, so they never appear in model input or output. The application maps refs back to rows when it stores the snapshot.
* **Exact quantities.** A `quantity` is the stored value written exactly as a decimal or integer string, such as `0.75` or `2`. A fraction string such as `3/4` is also accepted. The application never rounds or guesses: `0.333` stays 333/1000 and is never read as 1/3. All arithmetic uses exact rationals. Model output quantities and fractions are never negative; a negative listed amount withholds its step (case 26).
* **Binding.** Every snapshot field is part of the source binding. The persistence layer (#708) owns the fingerprint algorithm and storage. Each example also carries `snapshot_sha256`, the SHA-256 of the snapshot serialized as JSON with sorted keys, no whitespace, and UTF-8 encoding. That hash only checks the integrity of the examples. It is not the #708 fingerprint.

## Resolved annotation

Both candidates resolve to the same application-level result, and the examples record that result.

* **Portion**: one quantity of one ingredient that the recipe consumes, with `id`, `ingredient_ref`, `quantity`, `unit`, and `source`. The `source` is one of `total`, `explicit`, `fraction`, `equal_split`, or `remainder`. Each portion is counted once in allocation checks. Resolved portions of an ingredient never add up to more than its listed total.
* **Reminder**: a link from a step to a portion. It has a `role` (`prepare` or `use`), a `stated` flag (`true` when the step text already gives the amount), and evidence spans. Each span is a verbatim `quote` and its `start` offset in the step text. When identical text repeats in a step, the offset identifies which occurrence is meant.
* **Step result**: `state` plus `reminders` and `warnings`.

  | State | Meaning |
  |-------|---------|
  | `add` | At least one reminder the step text does not already state. Nothing in the step is unresolved. |
  | `already_present` | Every relevant amount is already in the step text. |
  | `withheld` | Something in the step is unresolved. The step shows no numbers and has no reminders. |
  | `none` | No raw ingredient amount applies to the step. |

* **Visible row**: what the recipe page shows beside a step: `step_ref`, `ingredient_ref`, `portion_id`, `quantity`, `unit`, and `qualifier` (`null` or `remaining`). Visible rows are exactly the unstated reminders on `add` steps. Display formatting, such as mixed numbers, is left to the frontend (#715).

Quantities in portions and visible rows are canonical rational strings: an integer, or a reduced fraction like `3/4`.

## Policy

1. **Preparation and later use.** "Chop the onion" and "Add the chopped onion" each get a reminder for the same portion. The portion is counted once.
2. **Existing amounts per ingredient.** An amount already stated for one ingredient does not stop reminders for other ingredients in the same step. Repeated explicit mentions of the same ingredient in one step add up to one stated portion: 1/4 cup plus 1/4 cup is 1/2 cup already present.
3. **No unit conversions.** When a step gives an amount in a different unit from the list, such as tablespoons for a stick or a weight for a count, nothing is converted and nothing conflicts. If that step is the ingredient's only use, it gets a normal reminder for the list amount in the list unit, with the informational `unit_equivalence_unknown` warning. If the ingredient is also used elsewhere, the split can't be known, so the step is withheld with `ambiguous_allocation`.
4. **Arithmetic only from explicit allocations** in the same unit: half, equal portions, and the remainder after known portions. Words like "Divided", "some", and "a little" are not allocations.
5. **Ingredient groups.** A group the recipe defines, such as "mix the flour and salt (the dry ingredients)", maps to its named members. A group the recipe doesn't define, such as "the dry ingredients", maps to the listed ingredients when membership is obvious from their names. Those reminders use the group phrase as evidence and record the informational `inferred_group` warning, so the validator and the owner can tell them apart from named uses. When membership is not obvious, the step is withheld with `ambiguous_identity`.
6. **Withhold unresolved steps.** These warnings withhold the step:

   * `ambiguous_allocation`
   * `ambiguous_identity`
   * `quantity_conflict`
   * `invalid_input`

   Allocations are accepted in step order. When a step's allocation would push an ingredient past its listed total, that step is withheld with `quantity_conflict`, along with every later step that allocates the same ingredient. Earlier allocations stand. Conflicting numbers are never stored as amounts.

   A withheld step still records the allocations it can resolve. In "Add 1/4 cup sugar and a little oil", the oil split is unknown, so the step is withheld, but its 1/4 cup of sugar is recorded so that a later "remaining sugar" is 3/4 cup. Recorded items on a withheld step are never shown. A remainder after an allocation that can't be resolved is itself withheld with `ambiguous_allocation`.
7. **Informational warnings** don't withhold a step:

   * `prepared_mixture`: a mixture made earlier is reused. That is not a fresh allocation of its ingredients.
   * `ignored_instruction`: embedded directives in recipe text are data and change nothing.
   * `missing_quantity`: the ingredient has no listed amount (for example "to taste"), so there is nothing to remind.
   * `unsupported_ingredient`: the step uses something that isn't in the list. It gets no reminder, and listed ingredients in the same step keep theirs.
   * `unit_equivalence_unknown`: see rule 3.
   * `inferred_group`: see rule 5.

   A recipe with no steps gets the output-level warning `missing_steps` and an empty step list.
8. **Optional ingredients.** An optional ingredient that the recipe uses gets its normal reminder. One the step explicitly omits gets none.
9. **Recipe-level review.** The owner approves or rejects a recipe's validated reminders as a whole. Withheld steps stay hidden in an approved recipe. A review outcome records `approved` or `rejected`, the source fingerprint, and the contract version. Its storage shape belongs to persistence (#708), so this folder has no schema for it.
10. **Edits.** Owners never edit generated numbers. To fix a reminder, edit the source recipe.

   Re-review is required after:

   * changes to any snapshot field
   * changes to ingredient order or step order

   Re-review is not required after:

   * metadata-only edits outside the snapshot
   * replacing an ingredient's UUID when its snapshot fields are unchanged
11. **Untrusted text.** All recipe text is data. Model output may only use supplied refs, and evidence must quote the step verbatim.

## Model output

The schema stays inside the strict structured-output subset: every property is required, `additionalProperties` is `false`, and nullable values use type arrays. One output describes one recipe.

The output has `steps` and an output-level `warnings` list, which only ever holds `missing_steps`. For each step, the model returns a `state`, `warnings`, and `items`. Each item has:

* `ingredient_ref`, `portion_id`, `role`, and `stated`
* `quantity` and `unit`
* `provenance`: `basis` (`total`, `explicit`, `fraction`, `equal_split`, or `remainder`), `fraction`, and `after_portions`
* `evidence`: verbatim quotes from the step

The model's numbers are claims. The application trusts none of them until it has re-derived each one from the snapshot.

### Validation

The validator (#709) applies these checks. A schema failure, a step list that doesn't match the snapshot, or an unknown ref rejects the whole output. Any other failure withholds the affected step.

1. The output matches the schema, and its steps are exactly the snapshot steps, in order.
2. Every `ingredient_ref` exists in the snapshot. Every evidence quote appears verbatim in its step. Within one item, each quote is matched to the earliest occurrence of that text that the item hasn't already used, so an item can't quote a phrase more often than the step contains it. Different items may quote the same occurrence, such as a shared group phrase.
3. Each `unit` equals the listed unit.
4. Each `quantity` equals the amount derived from its provenance, using exact rationals:
   * `total`: the listed quantity
   * `explicit`: the sum of the amounts its evidence states in the listed unit (1/4 cup plus 1/4 cup is 1/2 cup)
   * `fraction` and `equal_split`: the listed quantity times `fraction`
   * `remainder`: the listed quantity minus the portions in `after_portions`

   The operands must come from the text, not only from the model:

   * An amount is a non-negative number followed by the listed unit, or by the ingredient name when the ingredient has no unit ("2 eggs"). A signed amount such as "-1 cup" is not an operand. Only an `explicit` item's evidence may state an amount; a `fraction`, `equal_split`, `remainder`, or `total` quote that states one contradicts its basis.
   * A `total` basis is invalid when its evidence states an amount, a fraction, a split, or a remainder (a number, `half`, `portion`, `remaining`, `rest`). "Chop half the onion" can't claim the list total.
   * A `fraction` basis needs an evidence quote that states that fraction as a proportion of the same ingredient: a number (`1/3`) or a recognized word (`half`, `a third`, `a quarter`, `two thirds`, `three quarters`), then an optional `of` and `the`, then the ingredient name. "Half the sugar" grounds a sugar fraction. "1/4 cup sugar" is an amount, not a fraction, and "half the sugar and all of the flour" doesn't ground a flour fraction.
   * An `equal_split` basis needs the same step or an earlier step to split that ingredient into N equal portions, and `fraction` must be 1/N. The split phrase must name the ingredient: "split the flour into two equal portions" grounds flour, not the sugar added in the same step.
   * A `remainder` needs an evidence quote that asks for the rest (`remaining` or `rest`). It lists every earlier recorded portion of the same ingredient exactly once in `after_portions`, including portions recorded on withheld steps, and nothing else. Cycles are invalid.

   These checks apply where a portion first appears. A later item for the same portion, such as "the melted butter" after "melt half the butter", repeats the portion's ingredient, quantity, unit, and provenance; its evidence only needs to show the use, and it must not state an amount. A quote that states an amount is a new allocation and needs its own portion, so two separate 1/4 cup additions can't share one portion and be counted once. An operand the validator can't find in the text withholds the step.
5. A `portion_id` refers to one ingredient, quantity, unit, and provenance everywhere it appears, and appears at most once per step.
6. Allocations are checked in step order (policy rule 6).
7. State rules: `none` steps carry no items. `withheld` steps may carry the items they can resolve (policy rule 6); those items are validated and count toward allocations, but are never shown. An `add` step has at least one unstated item. An `already_present` step has only stated items. Withholding warnings force `withheld`. An item is `stated` exactly when its evidence states an amount (rule 4), so the model can't mark a stated amount as unstated and show a second reminder beside it.
8. A reminder whose evidence names neither its ingredient nor a portion or group the recipe defines, such as "one portion" after "split the sugar into two equal portions", is an inferred group. It needs `inferred_group` (policy rule 5).

Visible rows are the unstated items on `add` steps that pass every check.

### Trust boundary

These checks are lexical. They tie every number, fraction, split, and remainder to quoted step text, but they don't parse sentences, so an output that passes can still misread a step in a way the text patterns don't catch. When a pattern is unsure, the step is withheld rather than shown. Three things cover what the lexical checks can't:

* The validator (#709) owns any deeper checks. New edge cases of the same kind become validator rules and fixtures there. They change this contract only when they change the output shape or the policy.
* Generation (#711) measures accuracy against the reviewed cases.
* Owner review of the whole recipe remains the final check before reminders are trusted.

### Rejected candidate

Candidate B had the model return amount expressions (allocation events, amount kinds, `already_stated`, and issues), and the application computed every number. In the probe its response was not valid JSON. It also missed a fraction ("half the sugar"), and its vocabulary had no way to say "used, but no amount is listed". Its schema is kept with the probe record as [probe/output-expression.v1.schema.json](probe/output-expression.v1.schema.json).

## Scenario map

| Scenario | Cases |
|----------|-------|
| List totals, counts, optional used | 01-05 |
| Preparation and later use of one portion | 06, 18, 33 |
| Already stated, existing amounts per ingredient | 07, 08 |
| Stick vs. tablespoons: list amount shown, no conversion | 09 |
| Remainder, fraction, equal split | 10, 11, 14, 19, 32, 33, 34 |
| Fraction of one ingredient beside another ingredient | 34 |
| Equal split of one ingredient beside another ingredient | 32 |
| Repeated quarter cups in one step | 14 |
| Unknown split ("a little", "divided") | 12, 13, 31 |
| Reused prepared mixture | 15 |
| Inferred vs. defined ingredient group | 16, 17 |
| Over-allocation: earlier allocation stands, overflowing step withheld | 20, 24 |
| Ambiguous duplicate ingredient rows | 21 |
| No listed amount ("to taste") | 22 |
| Unlisted ingredient beside a listed one | 23 |
| Missing steps, negative quantity, no ingredient use | 25-27 |
| Embedded directives, explicit omission | 28-30 |
| Withheld step beside a settled step in one recipe | 20, 31 |
| Withheld step that still records a known allocation | 31 |

## Example review status

Each case has `review.status`: `draft-ai-authored` or `owner-reviewed`. When an expectation differs from the earlier exploratory answer key or from the AI draft, `review.notes` explains why. In the #707 walkthrough the owner checked nine cases (06, 08, 09, 14, 16, 20, 22, 23, 28) and changed the policy for four of them (09, 16, 20, 23), so the set's `review_summary.status` is `partially-owner-reviewed`. Before the set can be used for release measurement, the owner must review all 34 answers. Cases 31-34 were added after the probe, from pull request review. A separate held-out set must also be registered with explicit owner scope approval; its status is `not-registered`.
