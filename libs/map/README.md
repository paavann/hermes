# `@hermes/map`

Mapbox GL JS map engine for Hermes: GPU-rendered event layers, cross-event relationship arcs and actor vectors, viewport telemetry, event detail popups, citation highlights, story thread drawer, and historical timeline viewer.

The library is a browser-only rendering layer. It fetches from the REST API through TanStack Query and keeps shared map state in a Zustand store; it does not own server data or routing.

## Entry Points

| Export                              | Purpose                                                                                                                                                                        |
| :---------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `MapView`                           | Full-bleed Mapbox canvas with event cluster/pin, relationship/actor vector, citation, timeline, and story thread layers/drawers (`threadId`, `onThreadChange`, `popupInsets`). |
| `useMapStore`                       | Zustand store for viewport, selection, timeline mode, relationship layer toggle (`showRelationships`), citations, and focus requests.                                          |
| `MapConfigProvider`, `useMapConfig` | Injected `baseUrl`, `apiVer`, and `mapboxToken`; no direct env access.                                                                                                         |
| `CitedEvent`                        | Plotted chat-citation coordinate contract consumed by `citedEvents`.                                                                                                           |

## State And Data Flow

`useMapStore` is the single source of truth for:

- `viewport` — bounding box updated on `moveend`.
- `selectedEventId` / `selectedEventLngLat` — popup selection.
- `isTlMode` / `tlTargetId` — timeline drawer mode.
- `citedEvents` — chat citation rings rendered by a dedicated GeoJSON source.
- `focusRequest` — nonce-bearing camera request that flies to a cited event.
- `showRelationships` / `toggleRelationships` — visibility toggle for event-to-event relationship arcs.
- `showArcs` / `toggleArcs` — visibility toggle for every actor-to-event arc, with or without a selection.
- `showAllEdges` / `toggleAllEdges` — bypasses country-pair corridor bundling below zoom 4.5.
- `showDensity` / `toggleDensity` — category heatmap visibility.
- `enabledRelationshipTypes` / `toggleRelationshipType` — per-type relationship filter (`CAUSED`, `FOLLOW_UP`, `REACTION`, `RELATED`).
- `hoveredRelationshipType` / `setHoveredRelationshipType` — legend hover highlight state for relationship arcs.

Hooks fetch only from the injected API config:

- `useMapSnapshot` queries `/api/{apiVer}/events/snapshot` on mount and refreshes every 15 minutes (15 min stale time, no window-focus refetch) for the complete active event and relationship snapshot. `MapView` renders it directly; panning updates viewport telemetry/chat scope only and never issues a request.
- `useMapDataSync` queries `/api/{apiVer}/events/bbox` for the current viewport (5 s stale time) — retained as a viewport-scoped fallback.
- `useMapRelationships` queries `/api/{apiVer}/events/relationships` for active viewport relationship edges (5 s stale time) — retained as a viewport-scoped fallback.
- `useEventDetails` queries `/api/{apiVer}/events/{id}` for full summary, articles, extracted actors, and connected relationships (60 s stale time).
- `useThreadDetails` queries `/api/{apiVer}/threads/{threadId}` for narrative thread details and ordered member events (30 s stale time).
- `useTl` calls `POST /api/{apiVer}/events/tl/{id}`, polls every 3 s while `GENERATING`, and exposes `regenerate` with `force_refresh=true`.

`MapView` requires a TanStack Query client and a `MapConfigProvider` ancestor. Because Mapbox needs browser globals, the SSR client must mount it behind a lazy boundary.

## Rendering Model

- **Events & Clustering**: Events render from `events-source` via two cluster layers (`hermes-clusters`, `hermes-cluster-count`), one unclustered pin layer (`hermes-unclustered-point`, accented with a cyan stroke when `relationship_count > 0`), and a `hermes-story-pin-count` badge. Same-thread events within 50 km collapse into one story pin seeded by the highest-importance event; unthreaded and cross-thread events always stay distinct. The source is populated once from the world snapshot; Mapbox culls and clusters locally as the user pans. Clicking a cluster queries its leaves (`getClusterLeaves(clusterId, 200, 0)`): single-member leaves select and pan smoothly to the pin (`easeTo`), while multi-member clusters open `ClusterList`; clicking a story pin opens its story-grouped dossier so every member stays reachable, and clicking a single pin opens `EventPopup`.
- **Relationships & Actor Vectors**: `relationship-geojson.ts` builds great-circle arcs (with antimeridian splitting) and actor vector lines/anchors styled by `relationship-theme.ts` (`CAUSED`, `FOLLOW_UP`, `REACTION`, `RELATED`, dashed actor vectors), fed into `relationship-edges-source` (`hermes-relationship-arcs`, `hermes-relationship-arcs-active`), `relationship-partners-source` (`hermes-relationship-partners`), `actor-vectors-source` (`hermes-actor-vectors`), and `actor-anchors-source` (`hermes-actor-anchors`). Below zoom 4.5, relationship edges bundle into country-pair corridors with counts (`relationship-corridors.ts`); the `ALL EDGES` override draws individual arcs at any zoom. `CONNECTIONS` toggles event-to-event arcs, `ARCS` toggles every actor-to-event vector regardless of selection, and both are automatically hidden in timeline mode.
- **Category Density**: `density-source` holds every raw event point (never story-collapsed). One heatmap layer per category (`hermes-density-<slug>`) filters that source by `category`, weights points by `importance_score` and `article_count`, ramps from transparent to a lightened category core, and fades out by zoom 14. Layers insert beneath relationship arcs and event pins so both stay readable; the `DENSITY` HUD toggle controls them via `showDensity` (off by default), expands the footer legend to six categories while active, and timeline mode hides them.
- **Citations & Timelines**: Chat citations render from `cited-events-source` (`hermes-cited-points`). `TlPanel` injects and removes `tl-edges-layer` / `tl-nodes-layer` on mount/unmount.
- **Overlays**: `EventPopup` projects pin coordinates with `map.project()` via `requestAnimationFrame` (`PopupInsets` keeps clear of chat and story panels) and shows actors, connected events, syndication-collapsed articles (`ArticleSourceList`), thread links (`onThreadOpen`), `EXPLORE` chat pinning (`onExplore`), and timeline launch. `ClusterList` groups spatial clusters by story thread, `ConnectionPanel` and `RelationshipTooltip` inspect clicked/hovered edges and corridors, `StoryPanel` renders thread progression synchronized via URL `?thread=<id>`, `EventsLoader` signals the initial snapshot load, and `MapHud` provides the top/bottom tactical telemetry bars.
- The Mapbox instance lives in `useRef`, never `useState`, and is treated as a pure rendering sink.

## Commands

Run from the workspace root:

```bash
npx nx lint @hermes/map
npx nx typecheck @hermes/map
npx nx test @hermes/map
```

## Related Docs

- [`AGENTS.md`](AGENTS.md) — invariants and domain triggers.
- [`.agents/rules/standards.md`](.agents/rules/standards.md) — WebGL layer, projection, and camera conventions.
- [`docs/architecture.md`](../../docs/architecture.md) — spatial synchronization and system context.
