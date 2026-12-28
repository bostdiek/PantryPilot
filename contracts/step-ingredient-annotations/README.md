# Step ingredient annotation contract

Status: **frozen, version 1.0.0**. The selected model output is Candidate A, quantity with provenance ([ADR-002](../../docs/adr/ADR-002-step-ingredient-annotation-output-contract.md)). The examples are AI-authored. The owner has reviewed nine of them, and the set is not an owner-approved benchmark.

A change to any field, vocabulary, or rule in this folder needs a new contract version and a new ADR.

This folder defines what a step amount reminder is before storage, prompts, validation, and the recipe page are built. Issue #707 owns this contract. Persistence (#708), the validator (#709), and generation (#711) consume it.

## Contents

| Path | Purpose |
|------|---------|
| [schemas/snapshot.v1.schema.json](schemas/snapshot.v1.schema.json) | Source snapshot: the only recipe data a model sees |
| [schemas/output-quantity.v1.schema.json](schemas/output-quantity.v1.schema.json) | Selected model output: amounts plus provenance for each step |
| [examples/v1.json](examples/v1.json) | 36 development cases with expected portions, step results, and visible rows |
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
* **Reminder**: a link from a step to a portion. It has a `role` (`prepare` or `use`), a `stated` flag (`true` when the step text already gives the amount), and evidence spans. Each span is a verbatim `quote` and its `start` offset in the step text. When identical text repeats in a step, the offset identifies which occurrence is meant. `start` is a 0-based count of Unicode code points into the exact snapshot step text, with no normalization. JavaScript string indexes count UTF-16 code units, so JavaScript consumers must convert, for example by indexing `Array.from(text)`.
* **Step result**: `state` plus `reminders` and `warnings`.

  | State | Meaning |
  |-------|---------|
  | `add` | At least one reminder the step text does not already state. Nothing in the step is unresolved. |
  | `already_present` | Every relevant amount is already in the step text. |
  | `withheld` | Something in the step is unresolved. The step shows no numbers or reminders, but may record resolved allocations so later remainders can be calculated. |
  | `none` | No raw ingredient amount applies to the step. |

* **Visible row**: what the recipe page shows beside a step: `step_ref`, `ingredient_ref`, `portion_id`, `quantity`, `unit`, and `qualifier` (`null` or `remaining`). Visible rows are exactly the unstated reminders on `add` steps. Display formatting, such as mixed numbers, is left to the frontend (#715).

Quantities in portions and visible rows are canonical rational strings: an integer, or a reduced fraction with a denominator above 1, like `3/4`.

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

   Allocations are accepted in step order. When a step's allocation would push an ingredient past its listed total, that step is withheld with `quantity_conflict`, along with every later step that makes a new allocation of the same ingredient. Reusing a portion accepted earlier is not a new allocation, but reusing a portion that failed validation fails the same way, so that step is withheld too. Earlier allocations stand. Amounts of failed portions stay in the validator's tally as claimed, but they are never accepted as resolved portions or shown.

   A withheld step still records the allocations it can resolve. In "Add 1/4 cup sugar and a little oil", the oil split is unknown, so the step is withheld, but its 1/4 cup of sugar is recorded so that a later "remaining sugar" is 3/4 cup. Recorded items on a withheld step are never shown. A remainder after an allocation that can't be resolved is itself withheld with `ambiguous_allocation`.
7. **Informational warnings** don't withhold a step:

   * `prepared_mixture`: a mixture made earlier is reused. That is not a fresh allocation of its ingredients.
   * `ignored_instruction`: embedded directives in recipe text are data and change nothing.
   * `missing_quantity`: the ingredient has no listed amount (for example "to taste"), so there is nothing to remind.
   * `unsupported_ingredient`: the step uses something that isn't in the list. It gets no reminder, and listed ingredients in the same step keep theirs.
   * `unit_equivalence_unknown`: see rule 3.
   * `inferred_group`: see rule 5.

   A recipe with no steps gets the output-level warning `missing_steps` and an empty step list. The validator doesn't check this warning.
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

The model reads the recipe: it decides which ingredients a step uses, whether the step states an amount, and whether the step takes the whole amount, a fraction, an equal split, or the rest. The application doesn't second-guess that reading. It checks that the output is well formed and that every number follows exactly from the listed amounts and the stated provenance.

### Validation

The validator (#709) applies these checks. A schema failure, a step list that doesn't match the snapshot, or an unknown ref rejects the whole output. Any other failure withholds the affected step and adds a withholding warning to it:

* `quantity_conflict` for arithmetic, remainder-dependency, over-allocation, and portion failures
* `invalid_input` for evidence and state failures

Items on a failed step stay recorded as the model claimed them: they still count toward allocations, and later remainders still subtract them. A remainder that subtracts a failed portion fails the same way from the point of failure on (rule 5).

Each new portion gets at most one quantity failure, checked in this order: remainder dependencies (rule 4), then arithmetic (rules 3-4), then a failed portion that a remainder subtracts (rule 5), then over-allocation (rule 6). For example, a remainder that skips an earlier portion fails on its dependencies, even if its amount also overflows. Evidence (rule 2) is checked separately, so an item can fail both its evidence and one quantity check.

1. The output matches the schema, and its steps are exactly the snapshot steps, in order.
2. Every `ingredient_ref` exists in the snapshot. Every evidence quote appears verbatim in its step. Within one item, each quote is matched to the earliest occurrence of that text that the item hasn't already used, so an item can't quote a phrase more often than the step contains it. Items for different ingredients may quote the same occurrence, such as a shared group phrase. Items for the same ingredient in one step may not quote overlapping text, because one mention gives one reminder; to cite repeated text, one item quotes it more than once (case 14). A portion listed twice in one step fails only the portion check (rule 5); its repeat isn't also checked for overlap.
3. Each `unit` equals the listed unit.
4. Items need a listed quantity. An ingredient with no listed quantity gets no item; the step records `missing_quantity` instead (policy rule 7). Each `quantity` equals the amount derived from its provenance, using exact rationals:
   * `total`: the listed quantity
   * `explicit`: the amount the step states, as the model reads it. Because the step states it, the first item for an `explicit` portion is `stated`; later reuses may be unstated.
   * `fraction` and `equal_split`: the listed quantity times `fraction`
   * `remainder`: the listed quantity minus the portions in `after_portions`

   A `remainder` lists every earlier recorded portion of the same ingredient exactly once in `after_portions`, in order, including portions recorded on withheld steps, and nothing else. Because a remainder subtracts only earlier portions, dependencies can't form a cycle. `fraction` is `null` unless the basis is `fraction` or `equal_split`, and `after_portions` is empty unless the basis is `remainder`. A later item for an existing portion, such as "the melted butter" after "melt half the butter", repeats that portion's ingredient, quantity, unit, and provenance.
5. A `portion_id` refers to one ingredient, quantity, unit, and provenance everywhere it appears, and appears at most once per step. Quantities and fractions compare by rational value, so `0.5` and `1/2` are the same amount. The first item for a portion declares it. A later item that contradicts that declaration fails the portion check and adds no allocation. A portion fails when its first item fails an item check (rules 2-6) or a later item contradicts it. From that point on, every later item for a failed portion fails too, and so does every item for a remainder that subtracts it, even one declared before the failure; both report the portion's quantity failure if it has one, and otherwise its first failure. A remainder that subtracts several failed portions reports the first quantity failure among them, and evidence only if none has one. Failures apply forward only: steps checked before the failure stay as they were. A step that fails only a step-level check, such as a state rule, a portion listed twice in the step, or a failed sibling item, is withheld, but its other portions stay valid, like the known allocations on any withheld step.
6. Allocations are checked in step order (policy rule 6). Once an ingredient is over its total, every later new allocation of it fails too.
7. State rules: `none` steps carry no items. `withheld` steps may carry the items they can resolve (policy rule 6); those items are validated and count toward allocations, but are never shown. An `add` step has at least one unstated item. An `already_present` step has at least one item, and all of them are stated. A step is `withheld` exactly when it has a withholding warning.
8. When the model ties a reminder to an ingredient through a group the recipe never defines, such as "the dry ingredients" with no list of them, it adds `inferred_group` (policy rule 5). That is the model's reading; the validator applies the warning's effect but doesn't re-detect it.

Visible rows are the unstated items on `add` steps that pass every check.

### Trust boundary

Interpretation belongs to the model. The validator doesn't parse step text or match wording patterns, so it can't tell whether "half the sugar" was read as a fraction or as the whole amount. It only rejects outputs that are malformed, quote text the step doesn't contain, or don't add up. It also checks only the items the model returns: if the model leaves a known allocation off a withheld step, later arithmetic can't detect the gap. Two things cover reading accuracy:

* Generation (#711) measures the model against the reviewed cases, which spell out the intended reading of fractions, splits, remainders, stated amounts, and reused portions.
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
| Over-allocation: earlier allocation stands, overflowing step withheld | 20, 24, 35 |
| Later allocation after an overflow is withheld | 35 |
| Ambiguous duplicate ingredient rows | 21 |
| No listed amount ("to taste") | 22 |
| Unlisted ingredient beside a listed one | 23 |
| Missing steps, negative quantity, no ingredient use | 25-27 |
| Embedded directives, explicit omission | 28-30 |
| Emoji outside the Basic Multilingual Plane: offsets count code points | 36 |
| Withheld step beside a settled step in one recipe | 20, 31 |
| Withheld step that still records a known allocation | 31 |

## Example review status

Each case has `review.status`: `draft-ai-authored` or `owner-reviewed`. When an expectation differs from the earlier exploratory answer key or from the AI draft, `review.notes` explains why. In the #707 walkthrough the owner checked nine cases (06, 08, 09, 14, 16, 20, 22, 23, 28) and changed the policy for four of them (09, 16, 20, 23), so the set's `review_summary.status` is `partially-owner-reviewed`. Before the set can be used for release measurement, the owner must review all 36 answers. Cases 31-36 were added after the probe, from pull request review. A separate held-out set must also be registered with explicit owner scope approval; its status is `not-registered`.
