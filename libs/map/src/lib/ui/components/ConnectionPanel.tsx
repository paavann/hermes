import { ArrowSquareOut, X } from '@phosphor-icons/react';

import { cn } from '@hermes/ui-components';
import type { MapRelationshipEdgeResponse } from '@hermes/util-types';

import { relationshipTypeColor } from '../relationship-theme';

export interface ConnectionPanelProps {
  readonly edge: MapRelationshipEdgeResponse;
  readonly onClose: () => void;
  readonly onFocus: (eventId: string, lngLat: [number, number]) => void;
  readonly hasRightPanel?: boolean;
}

function EndpointButton({
  eventId,
  headline,
  category,
  categoryColor,
  location,
  longitude,
  latitude,
  onFocus,
}: {
  readonly eventId: string;
  readonly headline: string;
  readonly category: string;
  readonly categoryColor: string;
  readonly location: string | null;
  readonly longitude: number;
  readonly latitude: number;
  readonly onFocus: (eventId: string, lngLat: [number, number]) => void;
}): React.JSX.Element {
  return (
    <button
      type="button"
      onClick={() => onFocus(eventId, [longitude, latitude])}
      aria-label={`Focus ${headline}`}
      className="group flex w-full cursor-pointer items-start gap-2.5 border-b border-border-subtle/60 py-2.5 text-left transition-colors hover:bg-graphite focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-[-1px]"
    >
      <span
        className="mt-1 h-2 w-2 shrink-0"
        style={{ backgroundColor: categoryColor }}
        aria-hidden="true"
      />
      <span className="min-w-0 flex-1">
        <span className="line-clamp-2 block text-[10px] leading-relaxed text-bone/85 group-hover:text-ivory">
          {headline}
        </span>
        <span className="mt-1 flex items-center gap-2 text-[9px] uppercase tracking-[0.12em] text-slate-muted/45">
          <span>{category}</span>
          {location !== null ? (
            <span className="truncate">{location}</span>
          ) : null}
          <span className="ml-auto shrink-0 text-neon-blue/70">FOCUS →</span>
        </span>
      </span>
    </button>
  );
}

export function ConnectionPanel({
  edge,
  onClose,
  onFocus,
  hasRightPanel = false,
}: ConnectionPanelProps): React.JSX.Element {
  const color = relationshipTypeColor(edge.relationship_type);

  return (
    <aside
      aria-label="Connection details"
      className={cn(
        'pointer-events-auto absolute bottom-9 z-30 flex w-[23rem] max-w-[calc(100vw-2rem)] flex-col border border-border-bright bg-obsidian font-mono',
        hasRightPanel ? 'right-4 sm:right-[25rem]' : 'right-4',
      )}
    >
      <div className="flex items-center justify-between gap-3 border-b border-border-subtle bg-black px-3 py-2">
        <span className="flex min-w-0 items-center gap-2 text-[9px] font-bold uppercase tracking-[0.18em]">
          <span
            className="h-1.5 w-1.5 shrink-0"
            style={{ backgroundColor: color }}
            aria-hidden="true"
          />
          <span style={{ color }}>{edge.relationship_type}</span>
          <span className="tabular-nums text-slate-muted/45">
            {Math.round(edge.confidence * 100)}%
          </span>
        </span>
        <button
          type="button"
          onClick={onClose}
          aria-label="Close connection details"
          className="flex h-6 w-6 shrink-0 cursor-pointer items-center justify-center border border-border-bright text-bone transition-colors duration-100 hover:border-danger hover:bg-danger hover:text-black focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2"
        >
          <X size={12} weight="bold" aria-hidden="true" />
        </button>
      </div>

      <div className="custom-scrollbar max-h-[46vh] overflow-y-auto px-3">
        <EndpointButton
          eventId={edge.source_event_id}
          headline={edge.source_headline}
          category={edge.source_category}
          categoryColor={edge.source_category_color}
          location={edge.source_location_name}
          longitude={edge.source_longitude}
          latitude={edge.source_latitude}
          onFocus={onFocus}
        />
        <div className="flex items-center gap-2 py-1.5 text-[8px] uppercase tracking-[0.2em] text-slate-muted/35">
          <span className="text-neon-blue">↓</span>
          <span>LINKED TO</span>
        </div>
        <EndpointButton
          eventId={edge.target_event_id}
          headline={edge.target_headline}
          category={edge.target_category}
          categoryColor={edge.target_category_color}
          location={edge.target_location_name}
          longitude={edge.target_longitude}
          latitude={edge.target_latitude}
          onFocus={onFocus}
        />
        <div className="py-3">
          <div className="mb-1.5 flex items-center gap-1.5 text-[8px] uppercase tracking-[0.2em] text-slate-muted/40">
            <span className="text-signal-amber">RATIONALE</span>
          </div>
          <p className="text-[10px] leading-relaxed text-bone/75">
            {edge.rationale}
          </p>
        </div>
      </div>
      <div className="flex items-center justify-between border-t border-border-subtle/60 px-3 py-1.5 text-[8px] uppercase tracking-[0.16em] text-slate-muted/35">
        <span>EVENT RELATIONSHIP</span>
        <span className="flex items-center gap-1">
          <ArrowSquareOut size={9} weight="bold" aria-hidden="true" />
          FOCUS ENDPOINT
        </span>
      </div>
    </aside>
  );
}
