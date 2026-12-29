# ADR-002: Step Ingredient Annotation Output Contract

## Status

**Superseded by [ADR-003](./ADR-003-recipe-total-references-beside-target-steps.md).** The allocation contract described below was replaced before release; this record retains its historical decision and probe evidence.

## Context

Recipe steps often say "add the sugar" without the amount, so cooks scroll back to the ingredient list. Issue #706 adds step amount reminders that a model generates and the owner approves. Before storage (#708), validation (#709), generation (#710), and the recipe page (#715) are built, they need one contract that settles four things:

* what recipe data the model sees
* what the model returns
* what the application must check before it shows a number
* when a step should show nothing

Two output shapes were considered:

* **Candidate A, quantity with provenance.** The model returns each reminder's quantity and unit, plus how it got them: a list total, an amount stated in the step, a fraction or equal split of the total, or the remainder after named portions. The application re-derives every number from the snapshot and withholds anything that doesn't match.
* **Candidate B, expressions.** The model returns only amount expressions (allocation events, amount kinds, "already stated" flags), and the application computes every number and step state.

A bounded probe sent the 30 synthetic development cases to GPT-6 Luna at medium reasoning: one request per candidate, with tools disabled. The setup, raw outputs, and scores are in `contracts/step-ingredient-annotations/probe/`.

* Candidate A returned valid, schema-conformant output and matched 27 of the 27 draft-key rows.
* Candidate B's response was not valid JSON, so it failed under the probe's rules. Scored as a diagnostic only, its parseable prefix matched 26 of 27 rows. It treated "half the sugar" as an amount already stated, and it had no non-withholding way to say an ingredient has no listed amount.
* The only wrong numbers came from both candidates: each mapped the undefined group "the dry ingredients" to flour and salt.

The owner then reviewed nine cases and changed four policies:

* A step in a different unit shows the list amount, without conversion.
* Obvious undefined groups map to their members.
* Over-allocation keeps the earlier allocations. Only the overflowing step and later new allocations of that ingredient are withheld.
* An unlisted ingredient doesn't hide the listed ones in the same step.

Against the reviewed key, Candidate A has no wrong rows. Its only misses are steps that the probe-time prompt told it to withhold.

## Decision

Adopt Candidate A as the model output for version 1.0.0. The contract consists of:

* **Snapshot.** The model sees snapshot-local refs (`i1`, `s1`) and exact decimal quantities, never database UUIDs.
* **Model output.** `schemas/output-quantity.v1.schema.json`.
* **Resolved result.** Portions, reminders, step states (`add`, `already_present`, `withheld`, `none`), and visible rows. `examples/v1.json` records it for each case.
* **Policy and validation.** The rules in the contract README, including a warning vocabulary that separates withholding warnings from informational ones.

The application treats every model number as a claim. It shows a number only after re-deriving it from the snapshot and the stated provenance, and after the structural, evidence, and allocation checks pass. Reading the recipe text is the model's job; the validator doesn't parse it.

Candidate B is rejected. Its schema is kept with the probe record.

## Consequences

* **Easier**
  * Every visible number traces to a provenance rule the validator can recompute exactly. Arithmetic errors withhold a step instead of showing a wrong amount.
  * The output is close to what is displayed, so prompts, review screens, and tests can be read directly.
  * #709 starts from 36 valid outputs and 31 labelled invalid ones in `examples/v1-outputs.json`.
* **Harder or still open**
  * The validator checks arithmetic, not reading. A model can misread a step (for example, treat "half the sugar" as the whole amount) and still pass. Measurement in #710 against the reviewed cases and owner review are the mitigation.
  * Arithmetic checks can't judge meaning. A model can pick the wrong ingredients for a group with internally consistent numbers. The `inferred_group` warning, together with owner approval of the whole recipe, is the mitigation.
  * The evidence is one sample per candidate, on short synthetic cases, through a harness without provider-enforced structured output. Generation (#710) must measure again with the production prompt and strict mode. It must also confirm provider support for `pattern`, `minLength`, and `minItems`, or enforce them only in the validator.
  * The development set is only partly owner-reviewed (9 of 36). Full approval and a separate held-out set remain open, carried to #710. No release-quality claim is made.
  * Any change to the snapshot fields, output schema, vocabulary, or policy needs a new contract version and a superseding ADR.
