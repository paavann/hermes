# Hermes Map (`libs/map`)

Mapbox GL JS WebGL map engine, spatial queries, and timeline visualization library.

## 1. Commands

Run commands from the workspace root using project `@hermes/map`. See root `AGENTS.md` Commands table for syntax.

| Task          | Command                        |
| :------------ | :----------------------------- |
| **Lint**      | `npx nx lint @hermes/map`      |
| **Typecheck** | `npx nx typecheck @hermes/map` |
| **Test**      | `npx nx test @hermes/map`      |

## 2. Invariants

- **Store Authority**: `useMapStore` is the single source of truth for viewport bounding box (`viewport`), event selection (`selectedEventId`, `selectedEventLngLat`), timeline inspection mode (`isTlMode`, `tlTargetId`), citation focus requests (`focusEvent` nonce), cited-event highlights (`citedEvents`), and layer/filter controls (`showRelationships`, `showArcs`, `showDensity`, `showAllEdges`, `enabledRelationshipTypes`, `hoveredRelationshipType`).
- **Map Instance Storage**: Store `mapboxgl.Map` exclusively in `useRef<mapboxgl.Map | null>(null)`. Never store it in React `useState`.
- **Pure Rendering Sink**: The `mapboxgl.Map` instance is a pure rendering sink; never maintain internal map state that diverges from `useMapStore`. User map interactions dispatch directly into the store.
- **GPU Canvas Rendering**: Render clustered nodes, unclustered pins, story-pin collapse badges (`hermes-story-pin-count`), category density heatmaps (`hermes-density-*`), relationship arcs/country corridors, and actor vectors directly via WebGL canvas layers (`circle`, `line`, `heatmap`, and `symbol` layers in Mapbox). Never mount HTML DOM marker nodes (`new mapboxgl.Marker()`).
- **Decoupled Configuration**: Supply credentials and endpoints via `<MapConfigProvider>`; never access `process.env` or `import.meta.env` directly within `libs/map`.
- **Snapshot Synchronization**: `useMapSnapshot` fetches the complete active event/relationship snapshot on mount and refreshes every 15 minutes (15 min stale time, no window-focus refetch) via TanStack Query; `MapView` effects synchronize it into Mapbox GeoJSON sources and Mapbox culls/clusters locally on pan. Viewport-scoped `useMapDataSync` and `useMapRelationships` remain available as bbox-driven fallbacks. Active story thread selection (`threadId`) is controlled externally via props so it can synchronize with URL search parameters (`?thread=<id>`).

## 3. Domain Triggers

- **When editing Mapbox GL layers, shaders, or GIS styling**: Read `libs/map/.agents/rules/standards.md`.
- **When modifying map architecture, debouncing, or camera physics**: Read `libs/map/README.md` and the spatial synchronization section of the workspace [`docs/architecture.md`](../../docs/architecture.md).
