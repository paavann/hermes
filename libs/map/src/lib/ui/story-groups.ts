import type { MapEventResponse } from '@hermes/util-types';

export interface StoryGroup {
  readonly key: string;
  readonly threadId: string | null;
  readonly threadName: string | null;
  readonly events: MapEventResponse[];
  readonly maxImportance: number;
  readonly relationshipCount: number;
}

function byImportance(left: MapEventResponse, right: MapEventResponse): number {
  return right.importance_score - left.importance_score;
}

function buildGroup(
  key: string,
  threadId: string | null,
  events: readonly MapEventResponse[],
): StoryGroup {
  const threadName =
    events.find((event) => event.thread_name !== null)?.thread_name ?? null;
  const sorted = [...events].sort(byImportance);

  return {
    key,
    threadId,
    threadName,
    events: sorted,
    maxImportance: sorted[0]?.importance_score ?? 0,
    relationshipCount: sorted.reduce(
      (total, event) => total + (event.relationship_count ?? 0),
      0,
    ),
  };
}

/**
 * Group a spatial cluster into stories. Threaded events become one section per
 * story; unthreaded events fall into a single trailing UNTHREADED EVENTS section.
 */
export function groupEventsByStory(
  events: readonly MapEventResponse[],
): StoryGroup[] {
  const threaded = new Map<string, MapEventResponse[]>();
  const unthreaded: MapEventResponse[] = [];

  for (const event of events) {
    if (event.thread_id === null) {
      unthreaded.push(event);
      continue;
    }
    const members = threaded.get(event.thread_id);
    if (members === undefined) {
      threaded.set(event.thread_id, [event]);
    } else {
      members.push(event);
    }
  }

  const groups = Array.from(threaded.entries(), ([threadId, members]) =>
    buildGroup(`thread:${threadId}`, threadId, members),
  ).sort((left, right) => right.maxImportance - left.maxImportance);

  if (unthreaded.length > 0) {
    groups.push(buildGroup('other', null, unthreaded));
  }

  return groups;
}
