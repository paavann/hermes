import { describe, expect, it } from 'vitest';

import type { MapEventResponse } from '@hermes/util-types';

import {
  buildDensityGeoJson,
  densityCategories,
  densityColorExpression,
  densityLayerId,
  lightenHex,
  withAlpha,
} from './density-layer';

function makeEvent(
  overrides: Partial<MapEventResponse> & Pick<MapEventResponse, 'id'>,
): MapEventResponse {
  return {
    ai_headline: `Headline ${overrides.id}`,
    category: 'POLITICS',
    category_color: '#3b82f6',
    location_name: null,
    latitude: 10,
    longitude: 20,
    importance_score: 50,
    verification_status: 'CORROBORATED',
    selection_tier: 'PRIMARY',
    impact_level: 'MODERATE',
    scope: 'LOCAL',
    event_time: null,
    article_count: 1,
    source_count: 1,
    family_count: 1,
    independent_origin_count: 1,
    thread_id: null,
    thread_name: null,
    ...overrides,
  };
}

describe('densityCategories', () => {
  it('deduplicates categories and orders them by frequency then name', () => {
    const categories = densityCategories([
      makeEvent({
        id: 'a',
        category: 'HEALTH',
        category_color: '#ec4899',
      }),
      makeEvent({
        id: 'b',
        category: 'CONFLICT',
        category_color: '#ef4444',
      }),
      makeEvent({
        id: 'c',
        category: 'CONFLICT',
        category_color: '#ef4444',
      }),
    ]);

    expect(categories).toEqual([
      { category: 'CONFLICT', color: '#ef4444', count: 2 },
      { category: 'HEALTH', color: '#ec4899', count: 1 },
    ]);
  });

  it('falls back to the neutral category color for malformed values', () => {
    const [category] = densityCategories([
      makeEvent({ id: 'a', category: 'OTHER', category_color: 'not-a-color' }),
    ]);

    expect(category.color).toBe('#6b7280');
  });
});

describe('densityLayerId', () => {
  it('slugifies category names', () => {
    expect(densityLayerId('CONFLICT')).toBe('hermes-density-conflict');
    expect(densityLayerId('Science & Research')).toBe(
      'hermes-density-science-research',
    );
    expect(densityLayerId('  ')).toBe('hermes-density-other');
  });
});

describe('buildDensityGeoJson', () => {
  it('keeps every event as an independent density point', () => {
    const collection = buildDensityGeoJson([
      makeEvent({ id: 'a', category: 'CONFLICT', latitude: 10, longitude: 20 }),
      makeEvent({
        id: 'b',
        category: 'CONFLICT',
        latitude: 10,
        longitude: 20,
        importance_score: 80,
      }),
    ]);

    expect(collection.features).toHaveLength(2);
    expect(collection.features[0].geometry).toEqual({
      type: 'Point',
      coordinates: [20, 10],
    });
    expect(collection.features[1].properties).toEqual({
      id: 'b',
      category: 'CONFLICT',
      importance_score: 80,
      article_count: 1,
    });
  });
});

describe('density color ramp', () => {
  it('builds transparent-to-lightened category ramps', () => {
    expect(withAlpha('#3b82f6', 0.5)).toBe('rgba(59, 130, 246, 0.5)');
    expect(lightenHex('#000000', 0.5)).toBe('#808080');

    const expression = densityColorExpression('#3b82f6') as unknown[];
    expect(expression[0]).toBe('interpolate');
    expect(expression[1]).toEqual(['linear']);
    expect(expression[2]).toEqual(['heatmap-density']);
    expect(expression[3]).toBe(0);
    expect(expression[4]).toBe('rgba(0, 0, 0, 0)');
    expect(expression.at(-1)).toBe(lightenHex('#3b82f6', 0.45));
  });

  it('normalizes malformed colors before building the ramp', () => {
    const expression = densityColorExpression('bogus') as unknown[];
    expect(expression[4]).toBe('rgba(0, 0, 0, 0)');
    expect(expression[6]).toBe(withAlpha('#6b7280', 0.26));
  });
});
