import { useEffect, useState } from 'react';

import type { MapEventResponse } from '@hermes/util-types';

import { useMapStore } from '../../store/store';
import type { BoundingBox } from '../../store/store';
import { RELATIONSHIP_LEGEND_ITEMS } from '../relationship-theme';

export interface MapHudProps {
  readonly events: readonly MapEventResponse[];
  readonly isFetching: boolean;
}

function longitudeInRange(
  longitude: number,
  west: number,
  east: number,
): boolean {
  if (east - west >= 360) return true;
  const normalizedWest = (((west + 180) % 360) + 360) % 360 - 180;
  const normalizedEast = (((east + 180) % 360) + 360) % 360 - 180;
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
export function MapHud({ events, isFetching }: MapHudProps): React.JSX.Element {
  const viewport = useMapStore((state) => state.viewport);
  const showRelationships = useMapStore((state) => state.showRelationships);
  const toggleRelationships = useMapStore((state) => state.toggleRelationships);
  const clock = useUtcClock();

  const centerLat =
    viewport === null ? null : (viewport.north + viewport.south) / 2;
  const centerLon =
    viewport === null ? null : (viewport.east + viewport.west) / 2;
  const centerLng =
    centerLon !== null && centerLon > 180 ? centerLon - 360 : centerLon;

  const visibleEvents = events.filter((event) =>
    isInViewport(event, viewport),
  );

  const categories = Array.from(
    new Map(
      visibleEvents.map((event) => [event.category, event.category_color]),
    ),
  ).slice(0, 4);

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
          <span className="h-4 w-px bg-border-subtle" aria-hidden="true" />
          <span className="hidden items-center gap-2 text-[9px] uppercase tracking-[0.18em] text-slate-muted/55 sm:flex">
            <span className="h-1 w-1 bg-emerald-500 mb-0.5" aria-hidden="true" />
            <span>LIVE MAP</span>
          </span>
        </div>

        <div className="hidden items-center gap-5 text-[9px] uppercase tracking-[0.16em] text-slate-muted/55 md:flex">
          <span className="flex items-center gap-1.5">
            <span className="text-slate-muted/35">LAT</span>
            <span className="tabular-nums text-bone/85">
              {formatDegrees(centerLat, 'N', 'S')}
            </span>
          </span>
          <span className="flex items-center gap-1.5">
            <span className="text-slate-muted/35">LON</span>
            <span className="tabular-nums text-bone/85">
              {formatDegrees(centerLng, 'E', 'W')}
            </span>
          </span>
          <span className="h-3 w-px bg-border-subtle" aria-hidden="true" />
          <span className="flex items-center gap-1.5">
            <span className="text-slate-muted/35">EVENTS</span>
            <span className="tabular-nums text-neon-blue">
              {String(visibleEvents.length).padStart(3, '0')}
            </span>
          </span>
          {/* <span className="flex items-center gap-1.5">
            <span className="text-slate-muted/35">CITED</span>
            <span className="tabular-nums text-signal-amber">
              {String(citedCount).padStart(2, '0')}
            </span>
          </span> */}
        </div>

        <div className="flex shrink-0 items-center gap-3">
          <button
            type="button"
            onClick={toggleRelationships}
            aria-pressed={showRelationships}
            aria-label="Toggle event relationship links"
            className={`cursor-pointer border px-2 py-0.5 text-[9px] font-bold uppercase tracking-[0.16em] transition-colors focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2 ${
              showRelationships
                ? 'border-neon-blue/70 bg-neon-blue/10 text-neon-blue hover:border-neon-blue'
                : 'border-border-subtle bg-transparent text-slate-muted/60 hover:border-border-bright hover:text-bone'
            }`}
          >
            CONNECTIONS
          </button>
          <span className="h-3 w-px bg-border-subtle" aria-hidden="true" />
          <span className="tabular-nums text-[10px] tracking-[0.12em] text-bone/80">
            {clock}
          </span>
        </div>
      </header>

      <footer className="pointer-events-auto absolute inset-x-0 bottom-0 z-40 flex h-7 items-center justify-between gap-3 border-t border-border-subtle bg-black px-3 font-mono text-[9px] uppercase tracking-[0.14em] text-slate-muted/50">
        <div className="flex min-w-0 items-center gap-3 overflow-hidden">
          {/* <span className="shrink-0 text-slate-muted/35">SRID 4326</span> */}
          {/* <span className="h-2.5 w-px shrink-0 bg-border-subtle" aria-hidden="true" /> */}
          <span className="hidden shrink-0 sm:inline">MERCATOR</span>
          <span className="h-2.5 w-px shrink-0 bg-border-subtle sm:hidden" aria-hidden="true" />
          {categories.length > 0 ? (
            <div className="flex min-w-0 items-center gap-3 overflow-hidden ml-5">
              {categories.map(([category, color]) => (
                <span
                  key={category}
                  className="flex shrink-0 items-center gap-1.5"
                  title={category}
                >
                  <span
                    className="h-1.5 w-1.5 mb-0.5"
                    style={{ backgroundColor: color }}
                    aria-hidden="true"
                  />
                  <span className="truncate text-slate-muted/55">{category}</span>
                </span>
              ))}
            </div>
          ) : (
            <span className="flex items-center gap-1.5 text-signal-amber/70">
              <span className="h-1.5 w-1.5 bg-signal-amber" aria-hidden="true" />
              <span>AWAITING FEED</span>
            </span>
          )}
        </div>

        {showRelationships ? (
          <div
            aria-label="Relationship link legend"
            className="hidden shrink-0 items-center gap-3 md:flex"
          >
            {RELATIONSHIP_LEGEND_ITEMS.map((item) => (
              <span
                key={item.key}
                className="flex shrink-0 items-center gap-1.5 text-slate-muted/70"
                title={item.label}
              >
                {item.dashed ? (
                  <span
                    className="inline-block w-3 border-t-2 border-dashed"
                    style={{ borderColor: item.color }}
                    aria-hidden="true"
                  />
                ) : (
                  <span
                    className="inline-block h-0.5 w-3"
                    style={{ backgroundColor: item.color }}
                    aria-hidden="true"
                  />
                )}
                <span>{item.label}</span>
              </span>
            ))}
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
