import { useEffect, useMemo, useState } from 'react';

import type {
  EventRelationshipType,
  MapEventResponse,
  MapRelationshipEdgeResponse,
} from '@hermes/util-types';
import { cn } from '@hermes/ui-components';

import { useMapStore } from '../../store/store';
import type { BoundingBox } from '../../store/store';
import { CORRIDOR_MAX_ZOOM } from '../relationship-corridors';
import { RELATIONSHIP_TYPE_LEGEND_ITEMS } from '../relationship-theme';

export interface MapHudProps {
  readonly events: readonly MapEventResponse[];
  readonly isFetching: boolean;
  readonly relationships?: readonly MapRelationshipEdgeResponse[];
  readonly zoom?: number;
}

function toggleButtonClass(active: boolean): string {
  return cn(
    'cursor-pointer border px-2 py-0.5 text-[9px] font-bold uppercase tracking-[0.16em] transition-colors focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2',
    active
      ? 'border-neon-blue/70 bg-neon-blue/10 text-neon-blue hover:border-neon-blue'
      : 'border-border-subtle bg-transparent text-slate-muted/60 hover:border-border-bright hover:text-bone',
  );
}

function countRelationships(
  relationships: readonly MapRelationshipEdgeResponse[],
): Record<EventRelationshipType, number> {
  const counts: Record<EventRelationshipType, number> = {
    CAUSED: 0,
    FOLLOW_UP: 0,
    REACTION: 0,
    RELATED: 0,
  };
  for (const relationship of relationships) {
    counts[relationship.relationship_type] += 1;
  }
  return counts;
}

function longitudeInRange(
  longitude: number,
  west: number,
  east: number,
): boolean {
  if (east - west >= 360) return true;
  const normalizedWest = ((((west + 180) % 360) + 360) % 360) - 180;
  const normalizedEast = ((((east + 180) % 360) + 360) % 360) - 180;
  if (normalizedWest <= normalizedEast) {
    return longitude >= normalizedWest && longitude <= normalizedEast;
  }
  return longitude >= normalizedWest || longitude <= normalizedEast;
}

function isInViewport(
  event: MapEventResponse,
  viewport: BoundingBox | null,
): boolean {
  if (viewport === null) return true;
  if (event.latitude > viewport.north || event.latitude < viewport.south) {
    return false;
  }
  return longitudeInRange(event.longitude, viewport.west, viewport.east);
}

function formatDegrees(
  value: number | null,
  positive: string,
  negative: string,
): string {
  if (value === null || Number.isNaN(value)) {
    return '——';
  }
  const direction = value >= 0 ? positive : negative;
  return `${Math.abs(value).toFixed(2)}°${direction}`;
}

function useUtcClock(): string {
  const [clock, setClock] = useState<string>('--:--:-- UTC');

  useEffect(() => {
    const update = (): void => {
      setClock(`${new Date().toISOString().substring(11, 19)} UTC`);
    };

    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, []);

  return clock;
}

/**
 * Persistent command chrome for the live map: identity, viewport telemetry,
 * feed status, and a factual category legend derived from loaded events.
 */
export function MapHud({
  events,
  isFetching,
  relationships = [],
  zoom = 0,
}: MapHudProps): React.JSX.Element {
  const viewport = useMapStore((state) => state.viewport);
  const showRelationships = useMapStore((state) => state.showRelationships);
  const toggleRelationships = useMapStore((state) => state.toggleRelationships);
  const showArcs = useMapStore((state) => state.showArcs);
  const toggleArcs = useMapStore((state) => state.toggleArcs);
  const showDensity = useMapStore((state) => state.showDensity);
  const toggleDensity = useMapStore((state) => state.toggleDensity);
  const showAllEdges = useMapStore((state) => state.showAllEdges);
  const toggleAllEdges = useMapStore((state) => state.toggleAllEdges);
  const enabledRelationshipTypes = useMapStore(
    (state) => state.enabledRelationshipTypes,
  );
  const toggleRelationshipType = useMapStore(
    (state) => state.toggleRelationshipType,
  );
  const setHoveredRelationshipType = useMapStore(
    (state) => state.setHoveredRelationshipType,
  );
  const clock = useUtcClock();
  const relationshipCounts = useMemo(
    () => countRelationships(relationships),
    [relationships],
  );

  const centerLat =
    viewport === null ? null : (viewport.north + viewport.south) / 2;
  const centerLon =
    viewport === null ? null : (viewport.east + viewport.west) / 2;
  const centerLng =
    centerLon !== null && centerLon > 180 ? centerLon - 360 : centerLon;

  const visibleEvents = events.filter((event) => isInViewport(event, viewport));

  const categories = Array.from(
    new Map(
      visibleEvents.map((event) => [event.category, event.category_color]),
    ),
  ).slice(0, showDensity ? 6 : 4);

  return (
    <>
      <header className="pointer-events-auto absolute inset-x-0 top-0 z-40 flex h-12 items-center justify-between gap-3 border-b border-border-subtle bg-black px-3 font-mono md:px-4">
        <div className="flex min-w-0 items-center gap-3">
          <a
            href="/"
            aria-label="Hermes home"
            className="group flex items-center gap-2.5 transition-colors focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-4"
          >
            <span className="font-display text-[13px] font-semibold tracking-[0.18em] text-ivory">
              HERMES
            </span>
          </a>
          <span className="h-3 w-px bg-border-subtle" aria-hidden="true" />
          <span className="tabular-nums text-[10px] tracking-[0.12em] text-bone/80">
            {clock}
          </span>
        </div>

        <div className="pointer-events-none absolute left-1/2 top-1/2 hidden -translate-x-1/2 -translate-y-1/2 items-center gap-4 text-[9px] uppercase tracking-[0.16em] text-slate-muted/55 xl:flex">
          <span className="flex items-center gap-1.5">
            <span className="text-slate-muted/35">LAT</span>
            <span className="tabular-nums text-bone/85">
              {formatDegrees(centerLat, 'N', 'S')}
            </span>
          </span>
          <span className="h-3 w-px bg-border-subtle" aria-hidden="true" />
          <span className="flex items-center gap-1.5">
            <span className="text-slate-muted/35">LON</span>
            <span className="tabular-nums text-bone/85">
              {formatDegrees(centerLng, 'E', 'W')}
            </span>
          </span>
          <span className="h-3 w-px bg-border-subtle" aria-hidden="true" />
          <span className="flex items-center gap-2">
            <span className="text-slate-muted/35">EVENTS</span>
            <span className="tabular-nums text-neon-blue">
              {String(visibleEvents.length).padStart(3, '0')}
            </span>
          </span>
        </div>

        <div className="flex shrink-0 items-center gap-2">
          <button
            type="button"
            onClick={toggleRelationships}
            aria-pressed={showRelationships}
            aria-label="Toggle event relationship links"
            className={toggleButtonClass(showRelationships)}
          >
            CONNECTIONS
          </button>
          {showRelationships && zoom < CORRIDOR_MAX_ZOOM ? (
            <button
              type="button"
              onClick={toggleAllEdges}
              aria-pressed={showAllEdges}
              aria-label="Toggle all relationship edges"
              title="Bypass country corridors and draw every relationship edge"
              className={toggleButtonClass(showAllEdges)}
            >
              ALL EDGES
            </button>
          ) : null}
          <button
            type="button"
            onClick={toggleArcs}
            aria-pressed={showArcs}
            aria-label="Toggle all actor-to-event arcs"
            title="Show every actor-to-event connection on the map"
            className={toggleButtonClass(showArcs)}
          >
            ARCS
          </button>
          <button
            type="button"
            onClick={toggleDensity}
            aria-pressed={showDensity}
            aria-label="Toggle category density heatmap"
            title="Color-weighted event density by category"
            className={toggleButtonClass(showDensity)}
          >
            DENSITY
          </button>
        </div>
      </header>

      <footer className="pointer-events-auto absolute inset-x-0 bottom-0 z-40 flex h-7 items-center justify-between gap-3 border-t border-border-subtle bg-black px-3 font-mono text-[9px] uppercase tracking-[0.14em] text-slate-muted/50">
        <div className="flex min-w-0 items-center gap-3 overflow-hidden">
          {/* <span className="shrink-0 text-slate-muted/35">SRID 4326</span> */}
          {/* <span className="h-2.5 w-px shrink-0 bg-border-subtle" aria-hidden="true" /> */}
          <span className="hidden shrink-0 sm:inline">MERCATOR</span>
          <span
            className="h-2.5 w-px shrink-0 bg-border-subtle sm:hidden"
            aria-hidden="true"
          />
          {categories.length > 0 ? (
            <div
              className="flex min-w-0 items-center gap-3 overflow-hidden ml-5"
              role="list"
              aria-label="Category legend"
            >
              {categories.map(([category, color]) => (
                <span
                  key={category}
                  className="flex shrink-0 items-center gap-1.5"
                  title={category}
                  role="listitem"
                >
                  <span
                    className="h-1.5 w-1.5 mb-0.5"
                    style={{ backgroundColor: color }}
                    aria-hidden="true"
                  />
                  <span className="truncate text-slate-muted/55">
                    {category}
                  </span>
                </span>
              ))}
            </div>
          ) : (
            <span className="flex items-center gap-1.5 text-signal-amber/70">
              <span
                className="h-1.5 w-1.5 bg-signal-amber"
                aria-hidden="true"
              />
              <span>AWAITING FEED</span>
            </span>
          )}
        </div>

        {showRelationships ? (
          <div
            aria-label="Relationship link legend"
            className="hidden shrink-0 items-center gap-2 md:flex"
          >
            {RELATIONSHIP_TYPE_LEGEND_ITEMS.map((item) => {
              const enabled = enabledRelationshipTypes.includes(item.key);
              return (
                <button
                  key={item.key}
                  type="button"
                  onClick={() => toggleRelationshipType(item.key)}
                  onMouseEnter={() => setHoveredRelationshipType(item.key)}
                  onMouseLeave={() => setHoveredRelationshipType(null)}
                  onFocus={() => setHoveredRelationshipType(item.key)}
                  onBlur={() => setHoveredRelationshipType(null)}
                  aria-pressed={enabled}
                  aria-label={`Toggle ${item.label.toLowerCase()} relationship links`}
                  title={`${item.label} — ${relationshipCounts[item.key]} links`}
                  className={cn(
                    'flex shrink-0 cursor-pointer items-center gap-1.5 border border-transparent px-1 py-0.5 uppercase tracking-[0.14em] transition-colors hover:border-border-subtle focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-1',
                    enabled ? 'text-slate-muted/70' : 'text-slate-muted/25',
                  )}
                >
                  <span
                    className="inline-block h-0.5 w-3"
                    style={{
                      backgroundColor: item.color,
                      opacity: enabled ? 1 : 0.3,
                    }}
                    aria-hidden="true"
                  />
                  <span>{item.label}</span>
                  <span className="tabular-nums text-slate-muted/45">
                    {relationshipCounts[item.key]}
                  </span>
                </button>
              );
            })}
          </div>
        ) : null}

        {/* <div className="flex shrink-0 items-center gap-2 tabular-nums">
          <span className="hidden text-slate-muted/35 sm:inline">VIEWPORT</span>
          <span className="text-bone/70">
            {formatDegrees(centerLat, 'N', 'S')} /{' '}
            {formatDegrees(centerLng, 'E', 'W')}
          </span>
        </div> */}
      </footer>
    </>
  );
}
