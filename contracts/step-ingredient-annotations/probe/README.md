# Feasibility probe, December 2026

This folder records the bounded probe that informed the choice of output contract. It is feasibility evidence, not a release measurement. Every score here is a **draft-key score**: it is measured against `examples/v1.json` while most expected answers are still AI-authored and unapproved.

## Setup

| Item | Value |
|------|-------|
| Model and setting | GPT-6 Luna, medium reasoning |
| Requests | 2, one per candidate, no retries (the owner authorized at most 2) |
| Harness | Copilot task harness with tools disabled by instruction; no provider structured-output enforcement |
| Inputs | The 30 snapshots from the earlier draft of `examples/v1.json` (`examples_version` `1.0.0-draft`), one JSON line per case. They match cases 01-30 of the current file; cases 31-36 came later. |
| Prompts | [prompt-quantity.txt](prompt-quantity.txt) (SHA-256 prefix `27110242692589e9`) and [prompt-expression.txt](prompt-expression.txt) (`6c047134fb265775`), version `probe-1` |
| Raw outputs | [output-quantity.json](output-quantity.json) and [output-expression.json](output-expression.json), stored byte-for-byte as returned |
| Scores | [scores.json](scores.json) (draft key) and [scores-reviewed-key.json](scores-reviewed-key.json) |

Both prompts share the same policy text, which is adapted from the earlier V1.1 rules and the V2 candidate. They differ only in the output-mode section and the response schema. The schemas are [../schemas/output-quantity.v1.schema.json](../schemas/output-quantity.v1.schema.json) and the rejected [output-expression.v1.schema.json](output-expression.v1.schema.json), each with an `id` field added and wrapped as `{"cases": [...]}`. The quantity schema was later extended with the `inferred_group` warning after the owner walkthrough (see case 16 under Disagreements). Its quantity and fraction patterns were also tightened to reject negative values; the probe schema allowed a leading `-`. The probe prompts embed the earlier enum and patterns.

## Scoring method

A throwaway scorer, kept outside the repository, applied the following checks:

* It parsed each response and validated it against the wrapped schema.
* It checked that every reference exists, that steps appear in order, and that every evidence quote is a verbatim substring of its step.
* **Quantity candidate.** It recomputed each item from its provenance and the list total: `total`, `fraction`, `equal_split`, and `remainder` after the listed portions. It also checked the unit against the list and checked for over-allocation across distinct portions. Any mismatch withholds the step, as the application would.
* **Expression candidate.** A probe-only resolver grouped mentions by allocation event and computed amounts with exact rationals. It treated a step unit that differed from the list unit as `unit_equivalence_unknown`. It withheld every step touched by over-allocation and any step with an `unresolved` mention or a withholding issue. It then derived step states and visible rows. This resolver is not the #709 validator.
* Coverage uses the release formula `10 * C >= 9 * len(E)`. Here, `E` is the 27 expected visible rows and `C` counts exact matches on case, step, ingredient, quantity, and unit. Any produced row that is not in `E` counts as a wrong or extra numeric row.

## Results

| Measure | Quantity (A) | Expression (B) |
|---------|--------------|----------------|
| Response parses as JSON | Yes | **No**: valid JSON followed by a stray `]}` |
| Schema conformance | 0 errors | 0 errors in the parsed prefix (diagnostic only) |
| All 30 cases, steps in order, verbatim evidence | Yes | Yes (diagnostic only) |
| Application rejections after independent checks | 0 | 0 (diagnostic only) |
| Visible rows matched, `C / len(E)` | 27 / 27; coverage passes | 26 / 27 (diagnostic only) |
| Wrong or extra numeric rows | 2 (case 16) | 2 (case 16, diagnostic only) |
| Step-state agreement | 39 / 40 | 37 / 40 (diagnostic only) |

Under the plan's rules, a malformed response counts as a failure, so **Candidate B fails this probe**. The prefix scores show what it would have produced. They are not counted as a pass.

### Disagreements

* **Case 16, both candidates.** "Combine the dry ingredients" has no defined group, but both candidates treated flour and salt as the dry ingredients and showed their totals. The draft key withheld the step, so these rows scored as wrong. In the later walkthrough, the owner decided that obvious groups should map to their members (spec rule 5). The candidates' rows now match the key, but the spec also requires an `inferred_group` warning that neither probe prompt asked for. The application's arithmetic checks can't judge group membership. The production prompt (#711) should therefore ask the model to add `inferred_group` when it maps a group the recipe never defines (spec validation rule 8). The validator applies the warning's effect but doesn't re-detect it from the wording.
* **Case 11, expression only.** The model marked "half the sugar" as `already_stated`. A fraction word is not an amount, so the half-cup reminder was lost. The expression vocabulary leaves this judgment to the model.
* **Case 22, expression only.** For "salt to taste", the model used `action: unresolved` with `missing_quantity`. The resolver then withholds the step. The expected answer is `none`. The vocabulary has no action for "used, but no amount is listed".

### Rescore against the reviewed key

After the walkthrough, the same two responses were scored again against the reviewed examples (31 expected rows). The scorer still used the probe-time resolvers, which withhold on unit differences, unsupported ingredients, and every over-allocation. The results are in [scores-reviewed-key.json](scores-reviewed-key.json).

| Measure | Quantity (A) | Expression (B), diagnostic only |
|---------|--------------|---------------------------------|
| Visible rows matched | 29 / 31; coverage passes | 28 / 31 |
| Wrong or extra numeric rows | 0 | 0 |
| Step-state agreement | 37 / 40 | 35 / 40 |

Every remaining disagreement for candidate A is a withheld step that the reviewed policy now settles: cases 09, 20 s1, and 23. Candidate B also disagreed on cases 11 and 22, described above. The probe prompts told the models to withhold in those situations, so the models followed their instructions. These are safe misses, not wrong numbers. A prompt built from the reviewed policy (#711) must be measured again.

## Static provider-constraint check

Both schemas meet the strict structured-output subset that the scorer checked:

* Every object lists all of its properties as required.
* `additionalProperties` is `false` everywhere.
* Nullable values use type arrays.
* The maximum nesting depth is 7.

Both schemas also use `pattern`, `minLength`, and `minItems`. Some strict structured-output modes don't support these keywords. Before #711 binds a schema to a provider, confirm support, or strip the keywords from the provider copy and keep enforcing them in the validator.

## Limitations

* There was one sample per candidate with no repeats, so the results say nothing about variance.
* The harness did not enforce the schema while the model generated its output. With provider strict mode, the stray `]}` in Candidate B would probably not occur. The failure therefore says more about the harness than about the expression shape itself. The diagnostic disagreements on cases 11 and 22 are independent of the parse error.
* Cases 31-36 (a withheld step that keeps a known allocation, a split beside another ingredient, reused fraction and remainder portions, a fraction beside another ingredient, an allocation after an overflow, and emoji in step text) were added after the probe and were not sent to either candidate.
* The 30 cases are short synthetic fragments from the development set. Nothing here measures the held-out set, which is not registered yet, or real recipes.
* The Results table uses the draft key from before the owner walkthrough. The rescore table above uses the reviewed expectations and is stored separately in [scores-reviewed-key.json](scores-reviewed-key.json). Both rescores used the probe-time resolvers, so they measure the probe prompts, not the reviewed policy.
