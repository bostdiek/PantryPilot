export type StepState = 'add' | 'already_present' | 'withheld' | 'none';

export interface SnapshotIngredient {
  ref: string;
  name: string;
  quantity: string | null;
  unit: string | null;
  prep: { method: string | null; size_descriptor: string | null } | null;
  optional: boolean;
  note: string | null;
}

export interface SnapshotStep {
  ref: string;
  text: string;
}

export interface VisibleRow {
  step_ref: string;
  ingredient_ref: string;
  portion_id: string;
  quantity: string;
  unit: string | null;
  qualifier: 'remaining' | null;
}

export interface StepResult {
  step_ref: string;
  state: StepState;
  reminders: {
    portion_id: string;
    role: 'prepare' | 'use';
    stated: boolean;
    evidence: { quote: string; start: number }[];
  }[];
  warnings: string[];
}

export interface StepAnnotationExample {
  id: string;
  band: string;
  scenarios: string[];
  snapshot: {
    servings: { min: number | null; max: number | null } | null;
    ingredients: SnapshotIngredient[];
    steps: SnapshotStep[];
  };
  snapshot_sha256: string;
  expected: {
    case_warnings: string[];
    portions: {
      id: string;
      ingredient_ref: string;
      quantity: string;
      unit: string | null;
      source: string;
    }[];
    steps: StepResult[];
    visible_rows: VisibleRow[];
  };
  review: {
    status: 'draft-ai-authored' | 'owner-reviewed';
    notes: string | null;
  };
}

export interface StepAnnotationExamples {
  contract: string;
  examples_version: string;
  cases: StepAnnotationExample[];
}

// The contract folder sits at the repository root, shared with backend tests.
const exampleModules = import.meta.glob<StepAnnotationExamples>(
  '../../../../../contracts/step-ingredient-annotations/examples/*.json',
  { eager: true, import: 'default' }
);

/** Returns the examples for a version, or null when the folder is not mounted. */
export function loadStepAnnotationExamples(
  version = 'v1'
): StepAnnotationExamples | null {
  const match = Object.entries(exampleModules).find(([path]) =>
    path.endsWith(`/examples/${version}.json`)
  );
  return match ? match[1] : null;
}

/** Visible rows for one step, in display order. */
export function visibleRowsForStep(
  example: StepAnnotationExample,
  stepRef: string
): VisibleRow[] {
  return example.expected.visible_rows.filter(
    (row) => row.step_ref === stepRef
  );
}
