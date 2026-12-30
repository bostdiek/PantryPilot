import { describe, expect, it } from 'vitest';

import {
  loadStepAnnotationExamples,
  visibleRowsForStep,
} from './fixtures/stepAnnotationExamples';

const examples = loadStepAnnotationExamples();

// The frontend dev container mounts only apps/frontend; CI has the full checkout.
it.runIf(import.meta.env.CI)('finds the shared contract examples in CI', () => {
  expect(examples).not.toBeNull();
});

describe.skipIf(!examples)('step annotation contract examples', () => {
  const cases = examples?.cases ?? [];
  const byId = (id: string) => cases.find((c) => c.id === id)!;

  it('loads all 42 development cases', () => {
    expect(examples?.contract).toBe('pantrypilot.step-ingredient-annotations');
    expect(cases.map((c) => c.id)).toEqual(
      Array.from({ length: 42 }, (_, i) => String(i + 1).padStart(2, '0'))
    );
  });

  it('only shows rows on referenced steps and never on withheld steps', () => {
    for (const example of cases) {
      for (const step of example.expected.steps) {
        const rows = visibleRowsForStep(example, step.step_ref);
        if (step.state !== 'referenced') expect(rows).toEqual([]);
        else expect(rows.length).toBeGreaterThan(0);
      }
    }
  });

  it('counts evidence offsets in Unicode code points, not UTF-16 units', () => {
    for (const example of cases) {
      const texts = new Map(
        example.snapshot.steps.map((s) => [s.ref, Array.from(s.text)])
      );
      for (const step of example.expected.steps) {
        const codePoints = texts.get(step.step_ref)!;
        for (const { quote, start } of step.items.flatMap(
          (item) => item.evidence
        )) {
          const length = Array.from(quote).length;
          expect(codePoints.slice(start, start + length).join('')).toBe(quote);
        }
      }
    }
    const [step] = byId('36').snapshot.steps;
    expect(step.text.indexOf('olive oil')).toBe(12);
    expect(byId('36').expected.steps[0].items[0].evidence[0].start).toBe(11);
  });

  it('shows the recipe total beside preparation and later use steps', () => {
    const onion = byId('06');
    const [prep] = visibleRowsForStep(onion, 's1');
    const [use] = visibleRowsForStep(onion, 's2');
    expect(prep).toMatchObject({ quantity: '1', unit: null });
    expect(use).toMatchObject({
      quantity: prep.quantity,
      unit: prep.unit,
      reference_type: 'recipe_total_reference',
    });
  });

  it('shows determined step amounts for repeated uses and the remainder', () => {
    const example = byId('14');
    const rows = example.expected.visible_rows.filter(
      (row) => row.ingredient_ref === example.snapshot.ingredients[0].ref
    );
    expect(rows.map((row) => row.quantity)).toEqual(['1/2', '1/2']);
    expect(rows.every((row) => row.reference_type === 'step_amount')).toBe(
      true
    );
  });

  it('uses a labeled recipe total when a split is unknown', () => {
    const example = byId('12');
    expect(example.expected.visible_rows).toMatchObject([
      { quantity: '3', reference_type: 'recipe_total_reference' },
      { quantity: '3', reference_type: 'recipe_total_reference' },
    ]);
  });
});
