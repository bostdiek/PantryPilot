import { describe, it, expect } from 'vitest';
import {
  mapIngredientsForApi,
  normalizeIngredientsForForm,
} from '../ingredients';

describe('ingredients utils', () => {
  it('normalizeIngredientsForForm returns default row when empty', () => {
    const result = normalizeIngredientsForForm([]);
    expect(result).toHaveLength(1);
    expect(result[0]).toMatchObject({ name: '', quantity_unit: '', prep: {} });
  });

  it('normalizeIngredientsForForm fills optional fields', () => {
    const result = normalizeIngredientsForForm([{ name: 'Onion' }]);
    expect(result[0]).toMatchObject({
      name: 'Onion',
      quantity_value: undefined,
      quantity_unit: '',
      prep: {},
      is_optional: false,
    });
  });

  it('filters empty names and omits absent prep without dropping explicit blanks', () => {
    const result = mapIngredientsForApi([
      {
        name: 'Onion',
        quantity_value: 1,
        quantity_unit: '',
        prep: {},
        is_optional: false,
      },
      { name: '', quantity_value: 2 },
      { name: 'Garlic', prep: { method: '', size_descriptor: '' } },
      { name: 'Tomato', prep: { method: 'chopped' } },
    ]);

    expect(result).toHaveLength(3);
    expect(result[0]).toMatchObject({
      name: 'Onion',
      quantity_unit: undefined,
      prep: undefined,
    });
    expect(result[1]).toMatchObject({
      name: 'Garlic',
      prep: { method: '', size_descriptor: '' },
    });
    expect(result[2]).toMatchObject({
      name: 'Tomato',
      prep: { method: 'chopped', size_descriptor: undefined },
    });
  });
});
