import { useState } from 'react';
import { CaretDown, CaretRight, X } from '@phosphor-icons/react';

import type { MapEventResponse } from '@hermes/util-types';

import { groupEventsByStory } from '../story-groups';
import type { StoryGroup } from '../story-groups';

export interface ClusterListProps {
  readonly events: MapEventResponse[];
  readonly onSelect: (event: MapEventResponse) => void;
  readonly onClose: () => void;
  readonly onThreadOpen?: (threadId: string) => void;
  readonly hasRightPanel?: boolean;
}

const PREVIEW_INCIDENTS = 3;

interface IncidentRowProps {
  readonly event: MapEventResponse;
  readonly onSelect: (event: MapEventResponse) => void;
}

function IncidentRow({ event, onSelect }: IncidentRowProps): React.JSX.Element {
  return (
    <button
      type="button"
      onClick={() => onSelect(event)}
      className="group flex w-full cursor-pointer items-start gap-2.5 border-b border-border-subtle/60 py-2.5 pl-5 pr-3 text-left transition-colors duration-100 hover:bg-graphite focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-[-1px]"
    >
      <span
        className="mt-1 h-2 w-2 shrink-0"
        style={{ backgroundColor: event.category_color }}
        aria-hidden="true"
      />
      <span className="min-w-0 flex-1">
        <span className="line-clamp-2 block text-[11px] leading-snug text-bone/85 group-hover:text-ivory">
          {event.ai_headline}
        </span>
        <span className="mt-1 flex items-center gap-2 text-[9px] uppercase tracking-[0.12em] text-slate-muted/45">
          <span className="shrink-0">{event.category}</span>
          {event.location_name !== null ? (
            <span className="truncate">{event.location_name}</span>
          ) : null}
          {(event.relationship_count ?? 0) > 0 ? (
            <span className="shrink-0 border border-neon-blue/40 bg-neon-blue/10 px-1 py-px tabular-nums text-neon-blue">
              {event.relationship_count}{' '}
              {event.relationship_count === 1 ? 'LINK' : 'LINKS'}
            </span>
          ) : null}
          <span className="ml-auto shrink-0 tabular-nums text-signal-amber">
            {Math.round(event.importance_score)}
          </span>
        </span>
      </span>
    </button>
  );
}

interface StorySectionProps {
  readonly story: StoryGroup;
  readonly expanded: boolean;
  readonly onToggle: () => void;
  readonly onSelect: (event: MapEventResponse) => void;
  readonly onThreadOpen?: (threadId: string) => void;
}

function StorySection({
  story,
  expanded,
  onToggle,
  onSelect,
  onThreadOpen,
}: StorySectionProps): React.JSX.Element {
  const canOpenStory = story.threadId !== null && onThreadOpen !== undefined;
  const visibleEvents = expanded
    ? story.events
    : story.events.slice(0, PREVIEW_INCIDENTS);
  const hiddenCount = story.events.length - visibleEvents.length;
  const tint = story.events[0]?.category_color ?? '#00f0ff';

  const heading = (
    <>
      <span
        className="mt-1 h-2.5 w-1.5 shrink-0"
        style={{ backgroundColor: tint }}
        aria-hidden="true"
      />
      <span className="min-w-0 flex-1">
        <span className="flex items-center justify-between gap-2">
          <span className="truncate text-[10px] font-bold uppercase tracking-[0.14em] text-bone/90">
            {story.threadId === null
              ? 'UNTHREADED EVENTS'
              : (story.threadName ?? 'UNTITLED STORY')}
          </span>
          <span className="shrink-0 tabular-nums text-[9px] text-slate-muted/45">
            {String(story.events.length).padStart(2, '0')}{' '}
            {story.events.length === 1 ? 'EVENT' : 'EVENTS'}
          </span>
        </span>
        <span className="mt-1 flex items-center gap-2 text-[9px] uppercase tracking-[0.12em] text-slate-muted/40">
          {story.threadId === null ? (
            <span className="text-slate-muted/45">NO STORY THREAD</span>
          ) : null}
          <span className="flex items-center gap-1">
            <span className="text-slate-muted/30">IMPACT</span>
            <span className="tabular-nums text-signal-amber">
              {Math.round(story.maxImportance)}
            </span>
          </span>
          {story.relationshipCount > 0 ? (
            <span className="tabular-nums">
              {story.relationshipCount}{' '}
              {story.relationshipCount === 1 ? 'LINK' : 'LINKS'}
            </span>
          ) : null}
          {canOpenStory ? (
            <span className="ml-auto text-neon-blue/70">OPEN STORY →</span>
          ) : null}
        </span>
      </span>
    </>
  );

  return (
    <section className="border-b border-border-subtle">
      {canOpenStory ? (
        <button
          type="button"
          onClick={() => {
            if (story.threadId !== null && onThreadOpen !== undefined) {
              onThreadOpen(story.threadId);
            }
          }}
          aria-label={`Open story: ${story.threadName ?? 'untitled story'}`}
          className="flex w-full cursor-pointer items-start gap-2.5 bg-black px-3 py-2.5 text-left transition-colors duration-100 hover:bg-graphite focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-[-1px]"
        >
          {heading}
        </button>
      ) : (
        <div className="flex items-start gap-2.5 bg-black px-3 py-2.5">
          {heading}
        </div>
      )}

      {visibleEvents.map((event) => (
        <IncidentRow key={event.id} event={event} onSelect={onSelect} />
      ))}

      {hiddenCount > 0 || expanded ? (
        <button
          type="button"
          onClick={onToggle}
          aria-expanded={expanded}
          className="flex w-full cursor-pointer items-center gap-1.5 border-b border-border-subtle/40 py-1.5 pl-5 pr-3 text-left text-[9px] font-bold uppercase tracking-[0.14em] text-slate-muted/55 transition-colors hover:bg-graphite hover:text-neon-blue focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-[-1px]"
        >
          {expanded ? (
            <CaretDown size={10} weight="bold" aria-hidden="true" />
          ) : (
            <CaretRight size={10} weight="bold" aria-hidden="true" />
          )}
          <span>
            {expanded ? 'COLLAPSE' : `SHOW ALL (${story.events.length})`}
          </span>
        </button>
      ) : null}
    </section>
  );
}

export function ClusterList({
  events,
  onSelect,
  onClose,
  onThreadOpen,
  hasRightPanel = false,
}: ClusterListProps): React.JSX.Element {
  const [expandedStories, setExpandedStories] = useState<ReadonlySet<string>>(
    new Set(),
  );
  const stories = groupEventsByStory(events);
  const storyCount = stories.filter((story) => story.threadId !== null).length;
  const storyLabel =
    storyCount === 0
      ? 'NO STORY'
      : `${storyCount} ${storyCount === 1 ? 'STORY' : 'STORIES'}`;

  const toggleStory = (key: string): void => {
    setExpandedStories((previous) => {
      const next = new Set(previous);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  };

  return (
    <div
      role="region"
      aria-label="Events in cluster"
      className={`pointer-events-auto absolute top-16 z-20 flex max-h-[62vh] w-[23rem] max-w-[calc(100vw-2rem)] flex-col border border-border-bright bg-obsidian font-mono ${
        hasRightPanel ? 'right-4 sm:right-[25rem]' : 'right-4'
      }`}
    >
      <div className="flex items-center justify-between gap-3 border-b border-border-subtle bg-black px-3 py-2.5">
        <span className="flex min-w-0 items-center text-[10px] font-bold uppercase tracking-[0.2em] text-neon-blue">
          <span className="truncate tabular-nums">
            AREA // {storyLabel} · {events.length}{' '}
            {events.length === 1 ? 'EVENT' : 'EVENTS'}
          </span>
        </span>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close cluster list"
          className="flex h-7 w-7 shrink-0 cursor-pointer items-center justify-center border border-danger bg-danger text-black transition-colors duration-100 hover:border-danger-bright hover:bg-danger-bright focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2 active:scale-[0.98]"
        >
          <X size={13} weight="bold" aria-hidden="true" />
        </button>
      </div>

      <div className="custom-scrollbar overflow-y-auto">
        {stories.map((story) => (
          <StorySection
            key={story.key}
            story={story}
            expanded={expandedStories.has(story.key)}
            onToggle={() => toggleStory(story.key)}
            onSelect={onSelect}
            onThreadOpen={onThreadOpen}
          />
        ))}
      </div>
    </div>
  );
}
