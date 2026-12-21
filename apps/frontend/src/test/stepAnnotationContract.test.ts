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

  it('loads all 30 development cases', () => {
    expect(examples?.contract).toBe('pantrypilot.step-ingredient-annotations');
    expect(cases.map((c) => c.id)).toEqual(
      Array.from({ length: 30 }, (_, i) => String(i + 1).padStart(2, '0'))
    );
  });

  it('only shows rows on add steps and never on withheld steps', () => {
    for (const example of cases) {
      for (const step of example.expected.steps) {
        const rows = visibleRowsForStep(example, step.step_ref);
        if (step.state !== 'add') expect(rows).toEqual([]);
        else expect(rows.length).toBeGreaterThan(0);
      }
    }
  });

  it('shows the same portion beside the preparation and later use steps', () => {
    const onion = byId('06');
    const [prep] = visibleRowsForStep(onion, 's1');
    const [use] = visibleRowsForStep(onion, 's2');
    expect(prep).toMatchObject({ quantity: '1', unit: null });
    expect(use.portion_id).toBe(prep.portion_id);
  });

  it('labels remainder rows and skips amounts the step already states', () => {
    const sugar = byId('14');
    expect(visibleRowsForStep(sugar, 's1')).toEqual([]);
    expect(visibleRowsForStep(sugar, 's2')).toEqual([
      expect.objectContaining({
        quantity: '1/2',
        unit: 'cup',
        qualifier: 'remaining',
      }),
    ]);
  });
});
