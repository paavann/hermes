import { describe, expect, it } from 'vitest';

import type { MapEventResponse } from '@hermes/util-types';

import { groupEventsByStory } from './story-groups';

function makeEvent(
  id: string,
  overrides: Partial<MapEventResponse> = {},
): MapEventResponse {
  return {
    id,
    ai_headline: `Headline ${id}`,
    category: 'CONFLICT',
    category_color: '#ffb454',
    location_name: null,
    latitude: 0,
    longitude: 0,
    importance_score: 50,
    verification_status: 'CORROBORATED',
    selection_tier: 'PRIMARY',
    impact_level: 'MODERATE',
    scope: 'CITY',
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

describe('groupEventsByStory', () => {
  it('collects threaded events per story and trails unthreaded events', () => {
    const groups = groupEventsByStory([
      makeEvent('a', {
        thread_id: 'thread-1',
        thread_name: 'Story one',
        importance_score: 60,
        relationship_count: 2,
      }),
      makeEvent('b', {
        thread_id: 'thread-1',
        thread_name: 'Story one',
        importance_score: 80,
        relationship_count: 1,
      }),
      makeEvent('c', {
        thread_id: 'thread-2',
        thread_name: 'Story two',
        importance_score: 40,
      }),
      makeEvent('d', { importance_score: 90 }),
    ]);

    expect(groups.map((group) => group.key)).toEqual([
      'thread:thread-1',
      'thread:thread-2',
      'other',
    ]);

    const first = groups[0];
    expect(first.threadName).toBe('Story one');
    expect(first.events.map((event) => event.id)).toEqual(['b', 'a']);
    expect(first.maxImportance).toBe(80);
    expect(first.relationshipCount).toBe(3);

    expect(groups[2].threadId).toBeNull();
    expect(groups[2].events.map((event) => event.id)).toEqual(['d']);
  });
});
