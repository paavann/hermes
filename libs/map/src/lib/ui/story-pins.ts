import type { MapEventResponse } from '@hermes/util-types';

export const STORY_PIN_RADIUS_KM = 50;

const EARTH_RADIUS_KM = 6371;
const DEG_TO_RAD = Math.PI / 180;

export interface StoryPin {
  readonly key: string;
  readonly threadId: string | null;
  readonly events: MapEventResponse[];
  readonly representative: MapEventResponse;
  readonly isCollapsed: boolean;
}

export interface StoryPinProperties {
  readonly story_count: number;
  readonly story_event_ids: string;
}

function byImportance(left: MapEventResponse, right: MapEventResponse): number {
  return right.importance_score - left.importance_score;
}

export function haversineKm(
  aLat: number,
  aLng: number,
  bLat: number,
  bLng: number,
): number {
  const dLat = (bLat - aLat) * DEG_TO_RAD;
  const dLng = (bLng - aLng) * DEG_TO_RAD;
  const lat1 = aLat * DEG_TO_RAD;
  const lat2 = bLat * DEG_TO_RAD;
  const sinLat = Math.sin(dLat / 2);
  const sinLng = Math.sin(dLng / 2);
  const a = sinLat * sinLat + Math.cos(lat1) * Math.cos(lat2) * sinLng * sinLng;
  return 2 * EARTH_RADIUS_KM * Math.asin(Math.min(1, Math.sqrt(a)));
}

function buildPin(
  key: string,
  threadId: string | null,
  events: readonly MapEventResponse[],
): StoryPin {
  const sorted = [...events].sort(byImportance);
  return {
    key,
    threadId,
    events: sorted,
    representative: sorted[0],
    isCollapsed: sorted.length > 1,
  };
}

/**
 * Collapse same-story events within `STORY_PIN_RADIUS_KM` of the story's
 * highest-signal pin. Events from different threads, and unthreaded events,
 * always remain distinct pins even when they share a location.
 */
export function buildStoryPins(
  events: readonly MapEventResponse[],
): StoryPin[] {
  const pins: StoryPin[] = [];
  const threaded = new Map<string, MapEventResponse[]>();

  for (const event of events) {
    if (event.thread_id === null) {
      pins.push(buildPin(`event:${event.id}`, null, [event]));
      continue;
    }
    const members = threaded.get(event.thread_id);
    if (members === undefined) {
      threaded.set(event.thread_id, [event]);
    } else {
      members.push(event);
    }
  }

  for (const [threadId, members] of threaded) {
    const buckets: MapEventResponse[][] = [];
    for (const member of [...members].sort(byImportance)) {
      const bucket = buckets.find(
        ([representative]) =>
          haversineKm(
            representative.latitude,
            representative.longitude,
            member.latitude,
            member.longitude,
          ) <= STORY_PIN_RADIUS_KM,
      );
      if (bucket === undefined) {
        buckets.push([member]);
      } else {
        bucket.push(member);
      }
    }
    buckets.forEach((bucket, index) => {
      pins.push(buildPin(`story:${threadId}:${index}`, threadId, bucket));
    });
  }

  return pins.sort(
    (left, right) =>
      right.representative.importance_score -
      left.representative.importance_score,
  );
}

export function storyPinProperties(pin: StoryPin): StoryPinProperties {
  return {
    story_count: pin.events.length,
    story_event_ids: pin.events.map((event) => event.id).join(','),
  };
}

export function storyPinEventIds(
  properties: Record<string, unknown> | null | undefined,
): string[] {
  const raw = properties?.story_event_ids;
  if (typeof raw !== 'string' || raw.length === 0) return [];
  return raw.split(',').filter((id) => id.length > 0);
}
