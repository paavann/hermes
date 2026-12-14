import { describe, expect, it } from 'vitest';

import type { MapRelationshipEdgeResponse } from '@hermes/util-types';

import { buildRelationshipCorridors } from './relationship-corridors';

function makeEdge(
  id: string,
  overrides: Partial<MapRelationshipEdgeResponse> = {},
): MapRelationshipEdgeResponse {
  return {
    id,
    source_event_id: 'event-a',
    target_event_id: 'event-b',
    source_headline: 'Source',
    source_category: 'CONFLICT',
    source_category_color: '#ffb454',
    source_location_name: 'Washington',
    source_country_code: 'US',
    source_latitude: 38.9,
    source_longitude: -77.03,
    target_headline: 'Target',
    target_category: 'CONFLICT',
    target_category_color: '#ffb454',
    target_location_name: 'London',
    target_country_code: 'GB',
    target_latitude: 51.5,
    target_longitude: -0.12,
    relationship_type: 'CAUSED',
    confidence: 0.8,
    rationale: 'Linked',
    ...overrides,
  };
}

describe('buildRelationshipCorridors', () => {
  it('aggregates both directions of a country pair into one corridor', () => {
    const result = buildRelationshipCorridors([
      makeEdge('edge-1', { confidence: 0.8 }),
      makeEdge('edge-2', {
        source_country_code: 'GB',
        source_latitude: 51.5,
        source_longitude: -0.12,
        target_country_code: 'US',
        target_latitude: 38.9,
        target_longitude: -77.03,
        relationship_type: 'REACTION',
        confidence: 0.6,
      }),
    ]);

    expect(result.features).toHaveLength(1);
    const corridor = result.features[0];
    expect(corridor.properties.is_corridor).toBe(true);
    expect(corridor.properties.id).toBe('corridor:GB:US');
    expect(corridor.properties.edge_count).toBe(2);
    expect(corridor.properties.confidence).toBeCloseTo(0.7);
    expect(corridor.properties.relationship_types).toEqual([
      'CAUSED',
      'REACTION',
    ]);
    expect(corridor.properties.relationship_type).toBe('CAUSED');
    expect(corridor.properties.country_a).toBe('GB');
    expect(corridor.properties.country_b).toBe('US');
  });

  it('keeps edges without resolvable countries as individual arcs', () => {
    const result = buildRelationshipCorridors([
      makeEdge('edge-1', {
        source_country_code: null,
        target_country_code: 'GB',
      }),
    ]);

    expect(result.features.length).toBeGreaterThan(0);
    for (const feature of result.features) {
      expect(feature.properties.is_corridor).toBe(false);
      expect(feature.properties.id).toBe('edge-1');
      expect(feature.properties.edge_count).toBe(1);
    }
  });
});
