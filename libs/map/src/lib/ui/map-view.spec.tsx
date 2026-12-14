import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen } from '@testing-library/react';
import type { FeatureCollection } from 'geojson';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type {
  MapEventResponse,
  MapRelationshipEdgeResponse,
  MapSnapshotResponse,
} from '@hermes/util-types';

import { MapConfigProvider } from '../config-context';
import type { MapConfig } from '../config-context';
import { useMapSnapshot } from '../hooks/useMapSnapshot';
import { useMapStore } from '../store/store';
import { MapView } from './map-view';

vi.mock('../hooks/useMapSnapshot', () => ({
  useMapSnapshot: vi.fn(),
}));

vi.mock('../hooks/eventDetails', () => ({
  useEventDetails: vi.fn(() => ({
    data: null,
    isLoading: false,
    isError: false,
  })),
}));

const mapbox = vi.hoisted(() => {
  interface FakeHandler {
    (...args: unknown[]): void;
  }

  interface FakeMapInstance {
    options: Record<string, unknown>;
    handlers: Map<string, FakeHandler[]>;
    sourceData: Map<string, unknown>;
    setData: ReturnType<typeof vi.fn>;
    on: ReturnType<typeof vi.fn>;
    once: ReturnType<typeof vi.fn>;
    off: ReturnType<typeof vi.fn>;
    getCanvas: ReturnType<typeof vi.fn>;
    getBounds: ReturnType<typeof vi.fn>;
    getSource: ReturnType<typeof vi.fn>;
    addSource: ReturnType<typeof vi.fn>;
    removeSource: ReturnType<typeof vi.fn>;
    getLayer: ReturnType<typeof vi.fn>;
    addLayer: ReturnType<typeof vi.fn>;
    removeLayer: ReturnType<typeof vi.fn>;
    setLayoutProperty: ReturnType<typeof vi.fn>;
    setPaintProperty: ReturnType<typeof vi.fn>;
    setFilter: ReturnType<typeof vi.fn>;
    isStyleLoaded: ReturnType<typeof vi.fn>;
    queryRenderedFeatures: ReturnType<typeof vi.fn>;
    project: ReturnType<typeof vi.fn>;
    easeTo: ReturnType<typeof vi.fn>;
    flyTo: ReturnType<typeof vi.fn>;
    getZoom: ReturnType<typeof vi.fn>;
    remove: ReturnType<typeof vi.fn>;
  }

  const instances: FakeMapInstance[] = [];

  const module = {
    accessToken: '',
    Map: vi.fn(function (options: Record<string, unknown>) {
      const handlers = new Map<string, FakeHandler[]>();
      const sources = new Set<string>();
      const layers = new Set<string>();
      const sourceData = new Map<string, unknown>();
      const setData = vi.fn();

      const register = (event: string, args: unknown[]): void => {
        const handler = args.at(-1);
        if (typeof handler === 'function') {
          const list = handlers.get(event) ?? [];
          list.push(handler as FakeHandler);
          handlers.set(event, list);
        }
      };

      const instance: FakeMapInstance = {
        options,
        handlers,
        sourceData,
        setData,
        on: vi.fn((event: string, ...args: unknown[]) => register(event, args)),
        once: vi.fn((event: string, ...args: unknown[]) =>
          register(event, args),
        ),
        off: vi.fn(),
        getCanvas: vi.fn(() => ({ style: { cursor: '' } })),
        getBounds: vi.fn(() => ({
          getNorthEast: () => ({ lat: 40, lng: 20 }),
          getSouthWest: () => ({ lat: 10, lng: -10 }),
        })),
        getSource: vi.fn((id: string) =>
          sources.has(id)
            ? {
                setData: vi.fn((data: unknown) => {
                  sourceData.set(id, data);
                  setData(data);
                }),
                getClusterExpansionZoom: vi.fn(),
              }
            : undefined,
        ),
        addSource: vi.fn((id: string, _spec?: unknown) => {
          sources.add(id);
        }),
        removeSource: vi.fn((id: string) => {
          sources.delete(id);
        }),
        getLayer: vi.fn((id: string) => (layers.has(id) ? { id } : undefined)),
        addLayer: vi.fn((layer: { id: string }) => {
          layers.add(layer.id);
        }),
        removeLayer: vi.fn((id: string) => {
          layers.delete(id);
        }),
        setLayoutProperty: vi.fn(),
        setPaintProperty: vi.fn(),
        setFilter: vi.fn(),
        isStyleLoaded: vi.fn(() => true),
        queryRenderedFeatures: vi.fn(() => []),
        project: vi.fn(() => ({ x: 0, y: 0 })),
        easeTo: vi.fn(),
        flyTo: vi.fn(),
        getZoom: vi.fn(() => 2),
        remove: vi.fn(),
      };

      instances.push(instance);
      return instance;
    }),
  };

  return { module, instances };
});

vi.mock('mapbox-gl', () => ({
  default: mapbox.module,
}));

const CONFIG: MapConfig = {
  baseUrl: 'https://api.hermes.test',
  apiVer: 'v1',
  mapboxToken: 'pk.test-token',
};

const EVENTS: MapEventResponse[] = [
  {
    id: 'event-a',
    ai_headline: 'Lower ranked duplicate',
    category: 'CONFLICT',
    category_color: '#ffb454',
    location_name: null,
    latitude: 10.123456,
    longitude: 20.654321,
    importance_score: 40,
    verification_status: 'SINGLE_SOURCE',
    selection_tier: 'FILLER',
    impact_level: 'MINOR',
    scope: 'LOCAL',
    event_time: null,
    article_count: 1,
    source_count: 1,
    family_count: 1,
    independent_origin_count: 1,
    thread_id: null,
  },
  {
    id: 'event-b',
    ai_headline: 'Higher ranked duplicate',
    category: 'CONFLICT',
    category_color: '#ffb454',
    location_name: null,
    latitude: 10.123456,
    longitude: 20.654321,
    importance_score: 90,
    verification_status: 'CONFIRMED',
    selection_tier: 'PRIMARY',
    impact_level: 'CRITICAL',
    scope: 'COUNTRY',
    event_time: null,
    article_count: 3,
    source_count: 3,
    family_count: 3,
    independent_origin_count: 3,
    thread_id: null,
  },
  {
    id: 'event-c',
    ai_headline: 'Distinct location',
    category: 'HEALTH',
    category_color: '#f472b6',
    location_name: null,
    latitude: 11,
    longitude: 21,
    importance_score: 60,
    verification_status: 'CORROBORATED',
    selection_tier: 'PRIMARY',
    impact_level: 'MODERATE',
    scope: 'CITY',
    event_time: null,
    article_count: 2,
    source_count: 2,
    family_count: 2,
    independent_origin_count: 2,
    thread_id: null,
  },
];

const useMapSnapshotMock = vi.mocked(useMapSnapshot);

function makeSnapshot(
  events: MapEventResponse[],
  relationships: MapRelationshipEdgeResponse[] = [],
): MapSnapshotResponse {
  return {
    version: 'test-version',
    generated_at: '2026-12-02T00:00:00Z',
    events,
    relationships,
    truncated: false,
  };
}

function renderMapView(): ReturnType<typeof render> {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });

  return render(
    <MapConfigProvider config={CONFIG}>
      <QueryClientProvider client={client}>
        <MapView />
      </QueryClientProvider>
    </MapConfigProvider>,
  );
}

function emit(event: string): void {
  const instance = mapbox.instances[0];
  const handlers = instance?.handlers.get(event) ?? [];
  act(() => {
    handlers.forEach((handler) => handler());
  });
}

describe('MapView', () => {
  beforeEach(() => {
    mapbox.instances.length = 0;
    mapbox.module.accessToken = '';
    useMapSnapshotMock.mockReturnValue({
      data: makeSnapshot(EVENTS),
      isLoading: false,
    } as unknown as ReturnType<typeof useMapSnapshot>);
    useMapStore.setState({
      viewport: null,
      selectedEventId: null,
      selectedEventLngLat: null,
      isTlMode: false,
      tlTargetId: null,
      citedEvents: [],
      focusRequest: null,
      showRelationships: true,
      showArcs: false,
      showDensity: false,
      showAllEdges: false,
      enabledRelationshipTypes: ['CAUSED', 'FOLLOW_UP', 'REACTION', 'RELATED'],
      hoveredRelationshipType: null,
    });
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it('creates the Mapbox map from the injected config and syncs bounds', () => {
    renderMapView();

    const instance = mapbox.instances[0];
    expect(instance).toBeDefined();
    expect(mapbox.module.accessToken).toBe('pk.test-token');
    expect(mapbox.module.Map).toHaveBeenCalledWith(
      expect.objectContaining({
        container: expect.any(HTMLDivElement),
        center: [0, 20],
        zoom: 1.5,
        projection: 'mercator',
        maxPitch: 0,
        dragRotate: false,
        touchPitch: false,
        attributionControl: false,
        renderWorldCopies: false,
      }),
    );

    emit('moveend');

    expect(useMapStore.getState().viewport).toEqual({
      north: 40,
      south: 10,
      east: 20,
      west: -10,
    });
  });

  it('adds clustered event layers and keeps every event pin', () => {
    renderMapView();

    emit('load');
    const instance = mapbox.instances[0];

    expect(instance.addSource).toHaveBeenCalledWith(
      'events-source',
      expect.objectContaining({
        type: 'geojson',
        cluster: true,
        clusterMaxZoom: 18,
        clusterRadius: 50,
      }),
    );
    expect(instance.addSource).toHaveBeenCalledWith(
      'density-source',
      expect.objectContaining({ type: 'geojson' }),
    );
    expect(instance.addSource).toHaveBeenCalledWith(
      'cited-events-source',
      expect.objectContaining({ type: 'geojson' }),
    );
    expect(instance.addSource).toHaveBeenCalledWith(
      'relationship-edges-source',
      expect.objectContaining({ type: 'geojson' }),
    );
    expect(instance.addSource).toHaveBeenCalledWith(
      'actor-vectors-source',
      expect.objectContaining({ type: 'geojson' }),
    );
    expect(instance.addSource).toHaveBeenCalledWith(
      'actor-anchors-source',
      expect.objectContaining({ type: 'geojson' }),
    );
    expect(instance.addSource).toHaveBeenCalledWith(
      'relationship-active-edges-source',
      expect.objectContaining({ type: 'geojson' }),
    );
    expect(instance.addSource).toHaveBeenCalledWith(
      'relationship-partners-source',
      expect.objectContaining({ type: 'geojson' }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-relationship-arcs',
        source: 'relationship-edges-source',
      }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-relationship-arcs-active',
        source: 'relationship-active-edges-source',
      }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-actor-vectors',
        source: 'actor-vectors-source',
      }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-actor-anchors',
        source: 'actor-anchors-source',
      }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-clusters',
        source: 'events-source',
      }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-unclustered-point',
        source: 'events-source',
      }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-story-pin-count',
        source: 'events-source',
      }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-density-conflict',
        type: 'heatmap',
        source: 'density-source',
      }),
      'hermes-relationship-arcs',
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-density-health',
        type: 'heatmap',
        source: 'density-source',
      }),
      'hermes-relationship-arcs',
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'hermes-cited-points' }),
    );
    expect(instance.addLayer).toHaveBeenCalledWith(
      expect.objectContaining({
        id: 'hermes-relationship-partners',
        source: 'relationship-partners-source',
      }),
    );

    const syncedEvents = instance.sourceData.get(
      'events-source',
    ) as FeatureCollection;
    expect(syncedEvents.features).toHaveLength(3);
    expect(syncedEvents.features[0].properties?.id).toBe('event-b');
    expect(syncedEvents.features[0].properties?.rank).toBe(1);
    expect(syncedEvents.features[0].properties?.story_count).toBe(1);
    expect(syncedEvents.features[1].properties?.id).toBe('event-c');
    expect(syncedEvents.features[2].properties?.id).toBe('event-a');

    const densityPoints = instance.sourceData.get(
      'density-source',
    ) as FeatureCollection;
    expect(densityPoints.features).toHaveLength(3);
    expect(densityPoints.features[0].properties?.category).toBe('CONFLICT');
  });

  it('collapses same-story events within 50 km into one source feature', () => {
    const events: MapEventResponse[] = [
      {
        ...EVENTS[0],
        id: 'story-a',
        thread_id: 'thread-1',
        latitude: 40.7128,
        longitude: -74.006,
        importance_score: 60,
      },
      {
        ...EVENTS[1],
        id: 'story-b',
        thread_id: 'thread-1',
        latitude: 40.73,
        longitude: -73.98,
        importance_score: 80,
      },
    ];
    useMapSnapshotMock.mockReturnValue({
      data: makeSnapshot(events),
      isLoading: false,
    } as unknown as ReturnType<typeof useMapSnapshot>);

    renderMapView();
    emit('load');

    const instance = mapbox.instances[0];
    const syncedEvents = instance.sourceData.get(
      'events-source',
    ) as FeatureCollection;
    expect(syncedEvents.features).toHaveLength(1);
    expect(syncedEvents.features[0].properties?.id).toBe('story-b');
    expect(syncedEvents.features[0].properties?.story_count).toBe(2);
    expect(syncedEvents.features[0].properties?.story_event_ids).toBe(
      'story-b,story-a',
    );
  });

  it('shows the sync loader while fetching and swaps to the timeline panel', () => {
    useMapSnapshotMock.mockReturnValue({
      data: makeSnapshot(EVENTS),
      isLoading: true,
    } as unknown as ReturnType<typeof useMapSnapshot>);

    renderMapView();
    emit('load');

    expect(screen.getByText('SYNCING')).toBeTruthy();

    act(() => {
      useMapStore.getState().setTlMode(true);
    });

    expect(screen.getByText('TIMELINE')).toBeTruthy();
    expect(screen.queryByText('SYNCING')).toBeNull();

    const instance = mapbox.instances[0];
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-unclustered-point',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-cited-points',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-relationship-arcs',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-relationship-arcs-active',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-actor-vectors',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-actor-anchors',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-relationship-partners',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-density-conflict',
      'visibility',
      'none',
    );
  });

  it('toggles category density layers independently of event pins', () => {
    renderMapView();
    emit('load');
    const instance = mapbox.instances[0];
    instance.setLayoutProperty.mockClear();

    act(() => {
      useMapStore.getState().toggleDensity();
    });

    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-density-conflict',
      'visibility',
      'visible',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-density-health',
      'visibility',
      'visible',
    );
    expect(instance.setLayoutProperty).not.toHaveBeenCalledWith(
      'hermes-unclustered-point',
      'visibility',
      'none',
    );

    act(() => {
      useMapStore.getState().toggleDensity();
    });

    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-density-conflict',
      'visibility',
      'none',
    );
  });

  it('routes ego-network arcs into the active source while keeping static arcs persistent', () => {
    useMapSnapshotMock.mockReturnValue({
      data: makeSnapshot(EVENTS, [
        {
          id: 'edge-1',
          source_event_id: 'event-a',
          target_event_id: 'event-b',
          source_headline: 'A',
          source_category: 'CONFLICT',
          source_category_color: '#ffb454',
          source_location_name: 'Loc A',
          source_latitude: 10.123456,
          source_longitude: 20.654321,
          target_headline: 'B',
          target_category: 'CONFLICT',
          target_category_color: '#ffb454',
          target_location_name: 'Loc B',
          target_latitude: 11,
          target_longitude: 21,
          relationship_type: 'CAUSED',
          confidence: 0.9,
          rationale: 'Causal link',
        },
      ]),
      isLoading: false,
    } as unknown as ReturnType<typeof useMapSnapshot>);

    renderMapView();
    emit('load');

    const instance = mapbox.instances[0];
    const arcsLayer = instance.addLayer.mock.calls.find(
      ([layer]) => layer.id === 'hermes-relationship-arcs',
    )?.[0];
    expect(arcsLayer?.paint?.['line-color']).toEqual([
      'match',
      ['get', 'relationship_type'],
      'CAUSED',
      '#ffb454',
      'FOLLOW_UP',
      '#00f0ff',
      'REACTION',
      '#ff4fd8',
      'RELATED',
      '#b388ff',
      '#b388ff',
    ]);

    const activeBefore = instance.sourceData.get(
      'relationship-active-edges-source',
    ) as FeatureCollection;
    expect(activeBefore.features).toHaveLength(0);

    act(() => {
      useMapStore
        .getState()
        .setSelectedEventId('event-a', [20.654321, 10.123456]);
    });

    const activeAfter = instance.sourceData.get(
      'relationship-active-edges-source',
    ) as FeatureCollection;
    expect(activeAfter.features.length).toBeGreaterThan(0);
    expect(activeAfter.features[0].properties?.id).toBe('edge-1');

    const staticArcs = instance.sourceData.get(
      'relationship-edges-source',
    ) as FeatureCollection;
    expect(staticArcs.features.length).toBeGreaterThan(0);
  });

  it('applies enabled and hovered relationship-type filters to both arc layers', () => {
    useMapSnapshotMock.mockReturnValue({
      data: makeSnapshot(EVENTS, [
        {
          id: 'edge-1',
          source_event_id: 'event-a',
          target_event_id: 'event-b',
          source_headline: 'A',
          source_category: 'CONFLICT',
          source_category_color: '#ffb454',
          source_location_name: 'Loc A',
          source_latitude: 10.123456,
          source_longitude: 20.654321,
          target_headline: 'B',
          target_category: 'CONFLICT',
          target_category_color: '#ffb454',
          target_location_name: 'Loc B',
          target_latitude: 11,
          target_longitude: 21,
          relationship_type: 'REACTION',
          confidence: 0.9,
          rationale: 'Reaction link',
        },
      ]),
      isLoading: false,
    } as unknown as ReturnType<typeof useMapSnapshot>);

    renderMapView();
    emit('load');

    const instance = mapbox.instances[0];
    instance.setFilter.mockClear();

    act(() => {
      useMapStore.getState().toggleRelationshipType('REACTION');
    });

    const layerFilters = new Map<string, unknown>(
      instance.setFilter.mock.calls.map(([layer, filter]) => [
        layer as string,
        filter,
      ]),
    );
    for (const layer of [
      'hermes-relationship-arcs',
      'hermes-relationship-arcs-active',
    ]) {
      const serialized = JSON.stringify(layerFilters.get(layer));
      expect(serialized).not.toContain('REACTION');
      expect(serialized).toContain('CAUSED');
    }

    instance.setFilter.mockClear();
    act(() => {
      useMapStore.getState().setHoveredRelationshipType('FOLLOW_UP');
    });

    const hoveredFilter = JSON.stringify(
      instance.setFilter.mock.calls.at(-1)?.[1],
    );
    expect(hoveredFilter).toContain('FOLLOW_UP');
    expect(hoveredFilter).not.toContain('CAUSED');
  });

  it('swaps country corridors for individual arcs when zoom crosses the LOD threshold', () => {
    useMapSnapshotMock.mockReturnValue({
      data: makeSnapshot(EVENTS, [
        {
          id: 'edge-1',
          source_event_id: 'event-a',
          target_event_id: 'event-b',
          source_headline: 'A',
          source_category: 'CONFLICT',
          source_category_color: '#ffb454',
          source_location_name: 'Loc A',
          source_country_code: 'US',
          source_latitude: 10.123456,
          source_longitude: 20.654321,
          target_headline: 'B',
          target_category: 'CONFLICT',
          target_category_color: '#ffb454',
          target_location_name: 'Loc B',
          target_country_code: 'GB',
          target_latitude: 11,
          target_longitude: 21,
          relationship_type: 'CAUSED',
          confidence: 0.9,
          rationale: 'Causal link',
        },
      ]),
      isLoading: false,
    } as unknown as ReturnType<typeof useMapSnapshot>);

    renderMapView();
    emit('load');

    const instance = mapbox.instances[0];
    const corridors = instance.sourceData.get(
      'relationship-edges-source',
    ) as FeatureCollection;
    expect(corridors.features).toHaveLength(1);
    expect(corridors.features[0].properties?.is_corridor).toBe(true);
    expect(corridors.features[0].properties?.edge_count).toBe(1);

    instance.getZoom.mockReturnValue(6);
    emit('moveend');

    const individual = instance.sourceData.get(
      'relationship-edges-source',
    ) as FeatureCollection;
    expect(individual.features.length).toBeGreaterThan(0);
    expect(individual.features[0].properties?.is_corridor).toBe(false);
  });

  it('draws every individual edge below the corridor threshold when the override is on', () => {
    useMapSnapshotMock.mockReturnValue({
      data: makeSnapshot(EVENTS, [
        {
          id: 'edge-1',
          source_event_id: 'event-a',
          target_event_id: 'event-b',
          source_headline: 'A',
          source_category: 'CONFLICT',
          source_category_color: '#ffb454',
          source_location_name: 'Loc A',
          source_country_code: 'US',
          source_latitude: 10.123456,
          source_longitude: 20.654321,
          target_headline: 'B',
          target_category: 'CONFLICT',
          target_category_color: '#ffb454',
          target_location_name: 'Loc B',
          target_country_code: 'GB',
          target_latitude: 11,
          target_longitude: 21,
          relationship_type: 'CAUSED',
          confidence: 0.9,
          rationale: 'Causal link',
        },
      ]),
      isLoading: false,
    } as unknown as ReturnType<typeof useMapSnapshot>);

    renderMapView();
    emit('load');

    const instance = mapbox.instances[0];
    act(() => {
      useMapStore.getState().toggleAllEdges();
    });

    const individual = instance.sourceData.get(
      'relationship-edges-source',
    ) as FeatureCollection;
    expect(individual.features.length).toBeGreaterThan(0);
    expect(individual.features[0].properties?.is_corridor).toBe(false);
  });

  it('keeps arcs visible when connections are toggled off', () => {
    renderMapView();
    emit('load');

    const instance = mapbox.instances[0];

    act(() => {
      useMapStore.getState().toggleArcs();
    });

    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-actor-vectors',
      'visibility',
      'visible',
    );

    instance.setLayoutProperty.mockClear();

    act(() => {
      useMapStore.getState().toggleRelationships();
    });

    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-relationship-arcs',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-relationship-arcs-active',
      'visibility',
      'none',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-actor-vectors',
      'visibility',
      'visible',
    );
    expect(instance.setLayoutProperty).toHaveBeenCalledWith(
      'hermes-relationship-partners',
      'visibility',
      'none',
    );
  });

  it('flies to the focused event when a focus request is issued', () => {
    renderMapView();
    emit('load');

    act(() => {
      useMapStore.getState().focusEvent('event-a', [12.5, 34.5]);
    });

    expect(mapbox.instances[0].flyTo).toHaveBeenCalledWith({
      center: [12.5, 34.5],
      zoom: 6,
      duration: 1200,
      essential: true,
    });
  });

  it('removes the map instance on unmount', () => {
    const { unmount } = renderMapView();

    unmount();

    expect(mapbox.instances[0].remove).toHaveBeenCalledTimes(1);
  });
});
