import { describe, expect, it } from 'vitest';

import type { MapEventResponse } from '@hermes/util-types';

import {
  buildStoryPins,
  haversineKm,
  storyPinEventIds,
  storyPinProperties,
} from './story-pins';

const NYC = { lat: 40.7128, lng: -74.006 };
const BOSTON = { lat: 42.3601, lng: -71.0589 };

function makeEvent(
  overrides: Partial<MapEventResponse> & Pick<MapEventResponse, 'id'>,
): MapEventResponse {
  return {
    ai_headline: `Headline ${overrides.id}`,
    category: 'POLITICS',
    category_color: '#00f0ff',
    location_name: null,
    latitude: NYC.lat,
    longitude: NYC.lng,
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

describe('haversineKm', () => {
  it('measures great-circle distance', () => {
    const distance = haversineKm(NYC.lat, NYC.lng, BOSTON.lat, BOSTON.lng);
    expect(distance).toBeGreaterThan(300);
    expect(distance).toBeLessThan(320);
  });
});

describe('buildStoryPins', () => {
  it('collapses same-thread events within 50 km around the strongest pin', () => {
    const lower = makeEvent({
      id: 'event-lower',
      thread_id: 'thread-1',
      importance_score: 40,
    });
    const higher = makeEvent({
      id: 'event-higher',
      thread_id: 'thread-1',
      latitude: 40.73,
      longitude: -73.98,
      importance_score: 70,
    });

    const pins = buildStoryPins([lower, higher]);

    expect(pins).toHaveLength(1);
    expect(pins[0].threadId).toBe('thread-1');
    expect(pins[0].representative.id).toBe('event-higher');
    expect(pins[0].events.map((event) => event.id)).toEqual([
      'event-higher',
      'event-lower',
    ]);
    expect(pins[0].isCollapsed).toBe(true);
    expect(storyPinProperties(pins[0])).toEqual({
      story_count: 2,
      story_event_ids: 'event-higher,event-lower',
    });
  });

  it('keeps same-thread events beyond 50 km as separate pins', () => {
    const nyc = makeEvent({ id: 'event-nyc', thread_id: 'thread-1' });
    const boston = makeEvent({
      id: 'event-boston',
      thread_id: 'thread-1',
      latitude: BOSTON.lat,
      longitude: BOSTON.lng,
      importance_score: 80,
    });

    const pins = buildStoryPins([nyc, boston]);

    expect(pins).toHaveLength(2);
    expect(pins[0].representative.id).toBe('event-boston');
    expect(pins[1].representative.id).toBe('event-nyc');
    expect(pins.every((pin) => !pin.isCollapsed)).toBe(true);
  });

  it('never collapses events from different threads at one location', () => {
    const first = makeEvent({ id: 'event-a', thread_id: 'thread-1' });
    const second = makeEvent({
      id: 'event-b',
      thread_id: 'thread-2',
      importance_score: 90,
    });

    const pins = buildStoryPins([first, second]);

    expect(pins).toHaveLength(2);
    expect(pins.map((pin) => pin.representative.id)).toEqual([
      'event-b',
      'event-a',
    ]);
  });

  it('never collapses unthreaded events at one location', () => {
    const first = makeEvent({ id: 'event-a', thread_id: null });
    const second = makeEvent({ id: 'event-b', thread_id: null });

    const pins = buildStoryPins([first, second]);

    expect(pins).toHaveLength(2);
    expect(pins.every((pin) => pin.threadId === null)).toBe(true);
    expect(pins.every((pin) => !pin.isCollapsed)).toBe(true);
  });

  it('seeds each story bucket from its highest-importance event', () => {
    const strong = makeEvent({
      id: 'event-strong',
      thread_id: 'thread-1',
      latitude: 40.7128,
      longitude: -74.006,
      importance_score: 90,
    });
    const weak = makeEvent({
      id: 'event-weak',
      thread_id: 'thread-1',
      latitude: 41.15,
      longitude: -74.006,
      importance_score: 20,
    });

    const pins = buildStoryPins([weak, strong]);

    expect(pins).toHaveLength(1);
    expect(pins[0].representative.id).toBe('event-strong');
    expect(pins[0].events).toHaveLength(2);
  });
});

describe('storyPinEventIds', () => {
  it('parses the persisted story membership', () => {
    expect(
      storyPinEventIds({
        story_count: 2,
        story_event_ids: 'event-a,event-b',
      }),
    ).toEqual(['event-a', 'event-b']);
  });

  it('ignores missing or malformed membership', () => {
    expect(storyPinEventIds(null)).toEqual([]);
    expect(storyPinEventIds({})).toEqual([]);
    expect(storyPinEventIds({ story_event_ids: '' })).toEqual([]);
    expect(storyPinEventIds({ story_event_ids: 42 })).toEqual([]);
  });
});
