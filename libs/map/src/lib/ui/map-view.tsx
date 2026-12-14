import { useEffect, useMemo, useRef, useState } from 'react';
import mapboxgl from 'mapbox-gl';
import 'mapbox-gl/dist/mapbox-gl.css';
import { useMapStore } from '../store/store';
import { useMapSnapshot } from '../hooks/useMapSnapshot';

import { ClusterList } from './components/ClusterList';
import { ConnectionPanel } from './components/ConnectionPanel';
import { EventPopup } from './components/EventPopup';
import type { ExploreEventPayload, PopupInsets } from './components/EventPopup';
import { RelationshipTooltip } from './components/RelationshipTooltip';
import type { RelationshipHoverInfo } from './components/RelationshipTooltip';
import { StoryPanel } from './components/StoryPanel';
import { TlPanel } from './components/TlPanel';
import { EventsLoader } from './components/EventsLoader';
import { MapHud } from './components/MapHud';
import { createCitedGeoJson } from './cited-geojson';
import {
  buildActiveRelationshipEdges,
  buildActorGeoJson,
  buildRelationshipEdges,
  buildRelationshipPartners,
} from './relationship-geojson';
import {
  CORRIDOR_MAX_ZOOM,
  buildRelationshipCorridors,
} from './relationship-corridors';
import { ACTOR_VECTOR_COLOR, RELATIONSHIP_COLORS } from './relationship-theme';
import {
  buildDensityGeoJson,
  densityCategories,
  densityColorExpression,
  densityLayerId,
} from './density-layer';
import {
  buildStoryPins,
  storyPinEventIds,
  storyPinProperties,
} from './story-pins';
import type { FeatureCollection } from 'geojson';
import type {
  EventRelationshipType,
  MapEventResponse,
  MapRelationshipEdgeResponse,
} from '@hermes/util-types';
import { useMapConfig } from '../config-context';

export interface MapViewProps {
  readonly threadId?: string | null;
  readonly onThreadChange?: (threadId: string | null) => void;
  readonly onExploreEvent?: (event: ExploreEventPayload) => void;
  readonly popupInsets?: PopupInsets;
}

const EMPTY_EVENTS: MapEventResponse[] = [];
const EMPTY_RELATIONSHIPS: MapRelationshipEdgeResponse[] = [];
const EMPTY_ACTOR_OVERLAY = buildActorGeoJson([], null);

const ARC_COLOR_EXPRESSION: mapboxgl.ExpressionSpecification = [
  'match',
  ['get', 'relationship_type'],
  'CAUSED',
  RELATIONSHIP_COLORS.CAUSED,
  'FOLLOW_UP',
  RELATIONSHIP_COLORS.FOLLOW_UP,
  'REACTION',
  RELATIONSHIP_COLORS.REACTION,
  'RELATED',
  RELATIONSHIP_COLORS.RELATED,
  RELATIONSHIP_COLORS.RELATED,
];

function isRelationshipType(value: unknown): value is EventRelationshipType {
  return (
    value === 'CAUSED' ||
    value === 'FOLLOW_UP' ||
    value === 'REACTION' ||
    value === 'RELATED'
  );
}

function numericProperty(value: unknown, fallback: number): number {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string') {
    const parsed = Number(value);
    if (Number.isFinite(parsed)) return parsed;
  }
  return fallback;
}

function stringProperty(value: unknown): string | null {
  return typeof value === 'string' && value.length > 0 ? value : null;
}

function relationshipFilterExpression(
  types: readonly EventRelationshipType[],
  hovered: EventRelationshipType | null,
): mapboxgl.ExpressionSpecification {
  const activeTypes = hovered === null ? types : [hovered];
  if (activeTypes.length === 0) {
    return ['==', ['get', 'relationship_type'], '__none__'];
  }
  const clauses = activeTypes.map<mapboxgl.ExpressionSpecification>((type) => [
    'in',
    type,
    ['get', 'relationship_types'],
  ]);
  if (clauses.length === 1) return clauses[0];
  return ['any', ...clauses];
}

const createGeoJson = (events: MapEventResponse[]): FeatureCollection => ({
  type: 'FeatureCollection',
  features: buildStoryPins(events).map((pin, index) => ({
    type: 'Feature',
    geometry: {
      type: 'Point',
      coordinates: [pin.representative.longitude, pin.representative.latitude],
    },
    properties: {
      ...pin.representative,
      ...storyPinProperties(pin),
      rank: index + 1,
    },
  })),
});

function isMapEventProperties(
  properties: Record<string, unknown> | null,
): properties is Record<string, unknown> & MapEventResponse {
  return (
    properties !== null &&
    typeof properties.id === 'string' &&
    typeof properties.ai_headline === 'string' &&
    typeof properties.category === 'string' &&
    typeof properties.category_color === 'string' &&
    typeof properties.importance_score === 'number' &&
    (properties.location_name === null ||
      typeof properties.location_name === 'string') &&
    typeof properties.longitude === 'number' &&
    typeof properties.latitude === 'number'
  );
}

function storyLeafMembers(
  properties: Record<string, unknown> | null,
  eventsById: ReadonlyMap<string, MapEventResponse>,
): MapEventResponse[] {
  if (properties === null) return [];
  const ids = storyPinEventIds(properties);
  if (ids.length > 1) {
    return ids
      .map((id) => eventsById.get(id))
      .filter((event): event is MapEventResponse => event !== undefined);
  }
  return isMapEventProperties(properties) ? [properties] : [];
}

export function MapView({
  threadId = null,
  onThreadChange,
  onExploreEvent,
  popupInsets,
}: MapViewProps) {
  const config = useMapConfig();
  mapboxgl.accessToken = config.mapboxToken;

  const mapContainer = useRef<HTMLDivElement>(null);
  const map = useRef<mapboxgl.Map | null>(null);
  const [isMapReady, setIsMapReady] = useState(false);
  const [hoveredEventId, setHoveredEventId] = useState<string | null>(null);
  const [hoveredEdgeId, setHoveredEdgeId] = useState<string | null>(null);
  const [relationshipHover, setRelationshipHover] =
    useState<RelationshipHoverInfo | null>(null);
  const [selectedEdgeId, setSelectedEdgeId] = useState<string | null>(null);
  const [zoom, setZoom] = useState(1.5);
  const [clusterEvents, setClusterEvents] = useState<MapEventResponse[] | null>(
    null,
  );
  const setViewport = useMapStore((state) => state.setViewport);
  const setSelectedId = useMapStore((state) => state.setSelectedEventId);
  const focusEvent = useMapStore((state) => state.focusEvent);
  const { data: snapshot, isLoading } = useMapSnapshot();
  const events = snapshot?.events ?? EMPTY_EVENTS;
  const relationships = snapshot?.relationships ?? EMPTY_RELATIONSHIPS;
  const eventsById = useMemo(
    () => new Map(events.map((event) => [event.id, event])),
    [events],
  );
  const eventsByIdRef = useRef(eventsById);

  useEffect(() => {
    eventsByIdRef.current = eventsById;
  }, [eventsById]);

  const selectedEventId = useMapStore((s) => s.selectedEventId);
  const showRelationships = useMapStore((s) => s.showRelationships);
  const showArcs = useMapStore((s) => s.showArcs);
  const showDensity = useMapStore((s) => s.showDensity);
  const showAllEdges = useMapStore((s) => s.showAllEdges);
  const enabledRelationshipTypes = useMapStore(
    (s) => s.enabledRelationshipTypes,
  );
  const hoveredRelationshipType = useMapStore((s) => s.hoveredRelationshipType);
  const isTimelineMode = useMapStore((s) => s.isTlMode);
  const citedEvents = useMapStore((s) => s.citedEvents);
  const focusRequest = useMapStore((s) => s.focusRequest);
  const activeLinksEventId = isTimelineMode
    ? null
    : (selectedEventId ?? hoveredEventId);

  const edgeFeatures = useMemo(
    () => buildRelationshipEdges(relationships),
    [relationships],
  );
  const corridorFeatures = useMemo(
    () => buildRelationshipCorridors(relationships),
    [relationships],
  );
  const densityLayerIdsRef = useRef<string[]>([]);
  const densityCategoriesList = useMemo(
    () => densityCategories(events),
    [events],
  );
  const densityGeoJson = useMemo(() => buildDensityGeoJson(events), [events]);
  const showCorridors = !showAllEdges && zoom < CORRIDOR_MAX_ZOOM;
  const selectedEdge =
    selectedEdgeId === null
      ? null
      : (relationships.find((edge) => edge.id === selectedEdgeId) ?? null);

  useEffect(() => {
    if (!mapContainer.current || map.current) return;

    map.current = new mapboxgl.Map({
      container: mapContainer.current,
      style: 'mapbox://styles/pavann/cmtvb17eo006j01s727jq81q8',
      center: [0, 20],
      zoom: 1.5,
      projection: 'mercator',
      pitch: 0,
      maxPitch: 0,
      dragRotate: false,
      touchPitch: false,
      attributionControl: false,
      renderWorldCopies: false,
    });

    const updateBounds = () => {
      if (!map.current) return;
      const bounds = map.current.getBounds();
      if (bounds) {
        setViewport({
          north: bounds.getNorthEast().lat,
          south: bounds.getSouthWest().lat,
          east: bounds.getNorthEast().lng,
          west: bounds.getSouthWest().lng,
        });
      }
      setZoom(map.current.getZoom());
    };

    map.current.on('load', () => {
      setIsMapReady(true);

      const pinLngLat = (
        feature: mapboxgl.GeoJSONFeature | undefined,
        fallback: mapboxgl.LngLat,
      ): [number, number] => {
        const point = feature?.geometry;
        return point?.type === 'Point'
          ? [point.coordinates[0], point.coordinates[1]]
          : [fallback.lng, fallback.lat];
      };

      const handlePinClick = (e: mapboxgl.MapLayerMouseEvent) => {
        if (!map.current) return;
        const rendered = map.current.queryRenderedFeatures(e.point, {
          layers: ['hermes-unclustered-point', 'hermes-story-pin-count'],
        });
        const seen = new Set<string>();
        const features = rendered.filter((feature) => {
          const id = feature.properties?.id;
          if (typeof id !== 'string' || seen.has(id)) return false;
          seen.add(id);
          return true;
        });
        if (features.length === 0) return;

        const currentId = useMapStore.getState().selectedEventId;
        const position = features.findIndex(
          (feature) => feature.properties?.id === currentId,
        );
        const feature = features[(position + 1) % features.length];
        const properties = feature.properties ?? {};
        const lngLat = pinLngLat(feature, e.lngLat);
        const eventId = properties.id;
        if (typeof eventId !== 'string') return;

        const storyIds = storyPinEventIds(properties);
        if (storyIds.length > 1) {
          const members = storyIds
            .map((id) => eventsByIdRef.current.get(id))
            .filter(
              (member): member is MapEventResponse => member !== undefined,
            );
          if (members.length > 1) {
            setSelectedId(null);
            setSelectedEdgeId(null);
            setClusterEvents(members);
            map.current.easeTo({
              center: lngLat,
              duration: 400,
              easing: (t) => t,
            });
            return;
          }
        }

        setClusterEvents(null);
        setSelectedEdgeId(null);
        setSelectedId(eventId, lngLat);
        map.current.easeTo({
          center: lngLat,
          duration: 800,
          easing: (t) => t * (2 - t), // smooth ease out
        });
      };

      const handlePinEnter = (e: mapboxgl.MapLayerMouseEvent) => {
        if (map.current) map.current.getCanvas().style.cursor = 'pointer';
        const hoveredId = e.features?.[0]?.properties?.id;
        if (typeof hoveredId === 'string') {
          setHoveredEventId(hoveredId);
        }
      };

      const handlePinLeave = () => {
        if (map.current) map.current.getCanvas().style.cursor = '';
        setHoveredEventId(null);
      };

      for (const layer of [
        'hermes-unclustered-point',
        'hermes-story-pin-count',
      ]) {
        map.current?.on('click', layer, handlePinClick);
        map.current?.on('mouseenter', layer, handlePinEnter);
        map.current?.on('mouseleave', layer, handlePinLeave);
      }

      map.current?.on('click', 'hermes-cited-points', (e) => {
        if (e.features && e.features[0] && map.current) {
          const eventId = e.features[0].properties?.id;
          if (eventId) {
            const lngLat: [number, number] = [e.lngLat.lng, e.lngLat.lat];
            setSelectedEdgeId(null);
            setSelectedId(eventId, lngLat);

            map.current.easeTo({
              center: lngLat,
              duration: 800,
              easing: (t) => t * (2 - t),
            });
          }
        }
      });
      map.current?.on('mouseenter', 'hermes-cited-points', () => {
        if (map.current) map.current.getCanvas().style.cursor = 'pointer';
      });
      map.current?.on('mouseleave', 'hermes-cited-points', () => {
        if (map.current) map.current.getCanvas().style.cursor = '';
      });

      map.current?.on('click', 'hermes-relationship-partners', (e) => {
        if (e.features && e.features[0] && map.current) {
          const eventId = e.features[0].properties?.id;
          if (typeof eventId === 'string') {
            const point = e.features[0].geometry;
            const lngLat: [number, number] =
              point.type === 'Point'
                ? [point.coordinates[0], point.coordinates[1]]
                : [e.lngLat.lng, e.lngLat.lat];
            setClusterEvents(null);
            setSelectedEdgeId(null);
            setSelectedId(eventId, lngLat);

            map.current.easeTo({
              center: lngLat,
              duration: 800,
              easing: (t) => t * (2 - t),
            });
          }
        }
      });
      map.current?.on('mouseenter', 'hermes-relationship-partners', () => {
        if (map.current) map.current.getCanvas().style.cursor = 'pointer';
      });
      map.current?.on('mouseleave', 'hermes-relationship-partners', () => {
        if (map.current) map.current.getCanvas().style.cursor = '';
      });

      // Cluster inspection: list every member so collocated pins stay reachable.
      map.current?.on('click', 'hermes-clusters', (e) => {
        const features = map.current?.queryRenderedFeatures(e.point, {
          layers: ['hermes-clusters'],
        });
        const clusterFeature = features?.[0];
        if (!clusterFeature || !map.current) return;
        const clusterId = Number(clusterFeature.properties?.cluster_id);
        if (!Number.isFinite(clusterId)) return;

        const source = map.current.getSource('events-source') as
          | mapboxgl.GeoJSONSource
          | undefined;
        if (!source) return;

        source.getClusterLeaves(clusterId, 200, 0, (err, leaves) => {
          if (err || !leaves || leaves.length === 0) return;
          const membersById = new Map<string, MapEventResponse>();
          for (const leaf of leaves) {
            for (const member of storyLeafMembers(
              leaf.properties,
              eventsByIdRef.current,
            )) {
              membersById.set(member.id, member);
            }
          }
          const members = [...membersById.values()].sort(
            (left, right) => right.importance_score - left.importance_score,
          );
          if (members.length === 0) return;

          if (members.length === 1) {
            const [member] = members;
            const lngLat: [number, number] = [
              member.longitude,
              member.latitude,
            ];
            setClusterEvents(null);
            setSelectedEdgeId(null);
            setSelectedId(member.id, lngLat);
            map.current?.easeTo({
              center: lngLat,
              duration: 400,
              easing: (t) => t,
            });
            return;
          }

          setClusterEvents(members);
        });
      });

      map.current?.on('mouseenter', 'hermes-clusters', () => {
        if (map.current) map.current.getCanvas().style.cursor = 'pointer';
      });
      map.current?.on('mouseleave', 'hermes-clusters', () => {
        if (map.current) map.current.getCanvas().style.cursor = '';
      });

      const handleRelationshipMove = (e: mapboxgl.MapLayerMouseEvent) => {
        if (!map.current) return;
        const feature = e.features?.[0];
        if (!feature) return;
        const properties = feature.properties ?? {};
        const type = properties.relationship_type;
        if (!isRelationshipType(type)) return;

        const id = stringProperty(properties.id);
        const isCorridor = properties.is_corridor === true;
        const sourceHeadline = stringProperty(properties.source_headline);
        const targetHeadline = stringProperty(properties.target_headline);
        const countryA = stringProperty(properties.country_a);
        const countryB = stringProperty(properties.country_b);
        const label = isCorridor
          ? `${countryA ?? 'UNKNOWN'} → ${countryB ?? 'UNKNOWN'}`
          : `${sourceHeadline ?? 'EVENT'} → ${targetHeadline ?? 'EVENT'}`;

        map.current.getCanvas().style.cursor = 'pointer';
        setHoveredEdgeId(isCorridor ? null : id);
        setRelationshipHover((previous) => {
          if (
            previous !== null &&
            previous.kind === (isCorridor ? 'CORRIDOR' : 'EDGE') &&
            previous.label === label &&
            previous.type === type
          ) {
            return previous;
          }
          return {
            kind: isCorridor ? 'CORRIDOR' : 'EDGE',
            type,
            confidence: numericProperty(properties.confidence, 0),
            edgeCount: numericProperty(properties.edge_count, 1),
            label,
            x: e.point.x,
            y: e.point.y,
          };
        });
      };

      map.current?.on(
        'mousemove',
        'hermes-relationship-arcs',
        handleRelationshipMove,
      );
      map.current?.on('mouseleave', 'hermes-relationship-arcs', () => {
        if (map.current) map.current.getCanvas().style.cursor = '';
        setHoveredEdgeId(null);
        setRelationshipHover(null);
      });

      map.current?.on('click', 'hermes-relationship-arcs', (e) => {
        const feature = e.features?.[0];
        if (!feature || !map.current) return;
        const properties = feature.properties ?? {};
        if (properties.is_corridor === true) {
          setSelectedEdgeId(null);
          setRelationshipHover(null);
          map.current.easeTo({
            center: e.lngLat,
            zoom: Math.max(CORRIDOR_MAX_ZOOM + 1, map.current.getZoom() + 1.5),
            duration: 700,
            easing: (t) => t * (2 - t),
          });
          return;
        }
        const id = stringProperty(properties.id);
        if (id !== null) {
          setSelectedEdgeId(id);
        }
      });

      updateBounds();
      const initialLinksVisible =
        useMapStore.getState().showRelationships &&
        !useMapStore.getState().isTlMode;
      const initialArcsVisible =
        useMapStore.getState().showArcs && !useMapStore.getState().isTlMode;

      map.current?.addSource('relationship-edges-source', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
      });
      map.current?.addSource('relationship-active-edges-source', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
      });
      map.current?.addSource('relationship-partners-source', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
      });
      map.current?.addSource('actor-vectors-source', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
      });
      map.current?.addSource('actor-anchors-source', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
      });
      map.current?.addLayer({
        id: 'hermes-relationship-arcs',
        type: 'line',
        source: 'relationship-edges-source',
        layout: {
          visibility: initialLinksVisible ? 'visible' : 'none',
          'line-cap': 'round',
          'line-join': 'round',
        },
        paint: {
          'line-color': ARC_COLOR_EXPRESSION,
          'line-width': [
            'case',
            ['==', ['get', 'is_corridor'], true],
            [
              'interpolate',
              ['linear'],
              ['get', 'edge_count'],
              1,
              1.5,
              5,
              2.5,
              20,
              4,
              100,
              6,
            ],
            0.75,
          ],
          'line-opacity': [
            'case',
            ['==', ['get', 'is_corridor'], true],
            [
              'interpolate',
              ['linear'],
              ['get', 'confidence'],
              0.4,
              0.25,
              0.8,
              0.45,
              1,
              0.6,
            ],
            0.14,
          ],
          'line-emissive-strength': 1,
        },
      });
      map.current?.addLayer({
        id: 'hermes-relationship-arcs-active',
        type: 'line',
        source: 'relationship-active-edges-source',
        layout: {
          visibility: initialLinksVisible ? 'visible' : 'none',
          'line-cap': 'round',
          'line-join': 'round',
        },
        paint: {
          'line-color': ARC_COLOR_EXPRESSION,
          'line-width': 2.5,
          'line-opacity': 1,
          'line-emissive-strength': 1,
        },
      });
      map.current?.addLayer({
        id: 'hermes-actor-vectors',
        type: 'line',
        source: 'actor-vectors-source',
        layout: {
          visibility: initialArcsVisible ? 'visible' : 'none',
          'line-cap': 'round',
          'line-join': 'round',
        },
        paint: {
          'line-color': ACTOR_VECTOR_COLOR,
          'line-dasharray': [2.2, 2.2],
          'line-width': ['case', ['get', 'is_active'], 2.2, 1.2],
          'line-opacity': ['case', ['get', 'is_active'], 0.9, 0.4],
          'line-emissive-strength': 1,
        },
      });
      map.current?.addSource('density-source', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
      });
      map.current?.addSource('events-source', {
        type: 'geojson',
        data: { type: 'FeatureCollection', features: [] },
        cluster: true,
        clusterMaxZoom: 18,
        clusterRadius: 50,
      });
      map.current?.addLayer({
        id: 'hermes-clusters',
        type: 'circle',
        source: 'events-source',
        filter: ['has', 'point_count'],
        paint: {
          'circle-color': ['step', ['zoom'], '#0b0d10', 8, 'rgba(0, 0, 0, 0)'],
          'circle-radius': ['step', ['get', 'point_count'], 20, 10, 30, 50, 40],
          'circle-stroke-width': 1.5,
          'circle-stroke-color': '#00f0ff',
          'circle-stroke-opacity': 0.75,
          'circle-emissive-strength': 1,
        },
      });
      map.current?.addLayer({
        id: 'hermes-cluster-count',
        type: 'symbol',
        source: 'events-source',
        filter: ['has', 'point_count'],
        layout: {
          'text-field': '{point_count_abbreviated}',
          'text-font': ['JetBrains Mono Regular', 'Arial Unicode MS Bold'],
          'text-size': 12,
        },
        paint: {
          'text-color': '#00f0ff',
          'text-emissive-strength': 1,
        },
      });
      map.current?.addLayer({
        id: 'hermes-unclustered-point',
        type: 'circle',
        source: 'events-source',
        filter: ['!', ['has', 'point_count']],
        paint: {
          'circle-color': ['get', 'category_color'],
          'circle-radius': [
            'case',
            ['>', ['coalesce', ['get', 'story_count'], 1], 1],
            ['+', 13, ['min', ['get', 'story_count'], 7]],
            ['match', ['get', 'rank'], 1, 18, 2, 14, 3, 10, 6],
          ],
          'circle-stroke-width': [
            'case',
            ['>', ['coalesce', ['get', 'relationship_count'], 0], 0],
            2.2,
            1.5,
          ],
          'circle-stroke-color': [
            'case',
            ['>', ['coalesce', ['get', 'relationship_count'], 0], 0],
            '#00f0ff',
            '#f1ede2',
          ],
          'circle-stroke-opacity': [
            'case',
            ['>', ['coalesce', ['get', 'relationship_count'], 0], 0],
            0.85,
            0.45,
          ],
          'circle-emissive-strength': 1,
        },
      });
      map.current?.addLayer({
        id: 'hermes-story-pin-count',
        type: 'symbol',
        source: 'events-source',
        filter: [
          'all',
          ['!', ['has', 'point_count']],
          ['>', ['coalesce', ['get', 'story_count'], 1], 1],
        ],
        layout: {
          'text-field': ['to-string', ['get', 'story_count']],
          'text-font': ['JetBrains Mono Regular', 'Arial Unicode MS Bold'],
          'text-size': 9,
          'text-anchor': 'top',
          'text-offset': [0, 1.6],
          'text-allow-overlap': true,
        },
        paint: {
          'text-color': '#f1ede2',
          'text-halo-color': '#07080a',
          'text-halo-width': 1.5,
          'text-emissive-strength': 1,
        },
      });
      map.current?.addSource('cited-events-source', {
        type: 'geojson',
        data: createCitedGeoJson([]),
      });
      map.current?.addLayer({
        id: 'hermes-cited-points',
        type: 'circle',
        source: 'cited-events-source',
        paint: {
          'circle-radius': 22,
          'circle-color': 'rgba(0, 0, 0, 0)',
          'circle-stroke-width': 3,
          'circle-stroke-color': '#00f0ff',
          'circle-stroke-opacity': 0.95,
        },
      });
      map.current?.addLayer({
        id: 'hermes-relationship-partners',
        type: 'circle',
        source: 'relationship-partners-source',
        layout: {
          visibility: initialLinksVisible ? 'visible' : 'none',
        },
        paint: {
          'circle-radius': 18,
          'circle-color': 'rgba(0, 0, 0, 0)',
          'circle-stroke-width': 2.5,
          'circle-stroke-color': '#ffb454',
          'circle-stroke-opacity': 0.95,
          'circle-emissive-strength': 1,
        },
      });
      map.current?.addLayer({
        id: 'hermes-actor-anchors',
        type: 'symbol',
        source: 'actor-anchors-source',
        layout: {
          visibility: initialArcsVisible ? 'visible' : 'none',
          'text-field': ['concat', '◇ ', ['get', 'name']],
          'text-font': ['JetBrains Mono Regular', 'Arial Unicode MS Bold'],
          'text-size': 10,
          'text-allow-overlap': true,
          'text-offset': [0, -1.1],
        },
        paint: {
          'text-color': ACTOR_VECTOR_COLOR,
          'text-halo-color': '#0b0d10',
          'text-halo-width': 1.5,
          'text-opacity': 0.95,
          'text-emissive-strength': 1,
        },
      });
    });

    map.current.on('moveend', updateBounds);
    return () => {
      map.current?.remove();
      map.current = null;
    };
  }, [setViewport, setSelectedId, config.mapboxToken]);

  useEffect(() => {
    if (!isMapReady) return;

    const source = map.current?.getSource('events-source') as
      | mapboxgl.GeoJSONSource
      | undefined;
    source?.setData(createGeoJson(events));
  }, [isMapReady, events]);

  useEffect(() => {
    if (!isMapReady) return;
    const mapInstance = map.current;
    if (!mapInstance) return;

    (
      mapInstance.getSource('density-source') as
        | mapboxgl.GeoJSONSource
        | undefined
    )?.setData(densityGeoJson);
  }, [isMapReady, densityGeoJson]);

  useEffect(() => {
    if (!isMapReady) return;
    const mapInstance = map.current;
    if (!mapInstance) return;

    const visible = showDensity && !isTimelineMode;
    const wanted = new Set(
      densityCategoriesList.map((category) =>
        densityLayerId(category.category),
      ),
    );
    for (const layerId of densityLayerIdsRef.current) {
      if (!wanted.has(layerId) && mapInstance.getLayer(layerId)) {
        mapInstance.removeLayer(layerId);
      }
    }

    for (const category of densityCategoriesList) {
      const layerId = densityLayerId(category.category);
      if (!mapInstance.getLayer(layerId)) {
        mapInstance.addLayer(
          {
            id: layerId,
            type: 'heatmap',
            source: 'density-source',
            filter: ['==', ['get', 'category'], category.category],
            layout: {
              visibility: visible ? 'visible' : 'none',
            },
            paint: {
              'heatmap-weight': [
                '*',
                [
                  'interpolate',
                  ['linear'],
                  ['coalesce', ['get', 'importance_score'], 0],
                  0,
                  0.55,
                  100,
                  1,
                ],
                [
                  'interpolate',
                  ['linear'],
                  ['coalesce', ['get', 'article_count'], 1],
                  1,
                  1,
                  10,
                  1.4,
                ],
              ],
              'heatmap-intensity': [
                'interpolate',
                ['linear'],
                ['zoom'],
                2,
                1.4,
                8,
                1,
                12,
                0.8,
              ],
              'heatmap-radius': [
                'interpolate',
                ['linear'],
                ['zoom'],
                1,
                14,
                4,
                30,
                8,
                50,
                12,
                80,
              ],
              'heatmap-color': densityColorExpression(category.color),
              'heatmap-opacity': [
                'interpolate',
                ['linear'],
                ['zoom'],
                2,
                0.85,
                8,
                0.7,
                12,
                0.12,
                14,
                0,
              ],
            },
          },
          'hermes-relationship-arcs',
        );
      }
    }

    densityLayerIdsRef.current = densityCategoriesList.map((category) =>
      densityLayerId(category.category),
    );
    for (const layerId of densityLayerIdsRef.current) {
      if (mapInstance.getLayer(layerId)) {
        mapInstance.setLayoutProperty(
          layerId,
          'visibility',
          visible ? 'visible' : 'none',
        );
      }
    }
  }, [isMapReady, densityCategoriesList, showDensity, isTimelineMode]);

  useEffect(() => {
    if (clusterEvents === null) return;
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') setClusterEvents(null);
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [clusterEvents]);

  useEffect(() => {
    if (isTimelineMode) {
      setClusterEvents(null);
      setSelectedEdgeId(null);
    }
  }, [isTimelineMode]);

  useEffect(() => {
    if (!showRelationships) {
      setSelectedEdgeId(null);
      setHoveredEdgeId(null);
      setRelationshipHover(null);
    }
  }, [showRelationships]);

  useEffect(() => {
    if (!map.current) return;

    const updateCitedSource = () => {
      const source = map.current?.getSource('cited-events-source') as
        | mapboxgl.GeoJSONSource
        | undefined;
      source?.setData(createCitedGeoJson(citedEvents));
    };

    if (map.current.isStyleLoaded()) {
      updateCitedSource();
    } else {
      map.current.once('load', updateCitedSource);
      map.current.once('style.load', updateCitedSource);
    }
  }, [citedEvents]);

  useEffect(() => {
    if (!isMapReady) return;
    const mapInstance = map.current;
    if (!mapInstance) return;

    const source = mapInstance.getSource('relationship-edges-source') as
      | mapboxgl.GeoJSONSource
      | undefined;
    source?.setData(showCorridors ? corridorFeatures : edgeFeatures);
  }, [isMapReady, showCorridors, corridorFeatures, edgeFeatures]);

  useEffect(() => {
    if (!isMapReady) return;
    const mapInstance = map.current;
    if (!mapInstance) return;

    const activeEdges = buildActiveRelationshipEdges(
      relationships,
      activeLinksEventId,
      hoveredEdgeId,
    );
    const partners = buildRelationshipPartners(
      relationships,
      activeLinksEventId,
    );

    (
      mapInstance.getSource('relationship-active-edges-source') as
        | mapboxgl.GeoJSONSource
        | undefined
    )?.setData(activeEdges);
    (
      mapInstance.getSource('relationship-partners-source') as
        | mapboxgl.GeoJSONSource
        | undefined
    )?.setData(partners);
  }, [isMapReady, relationships, activeLinksEventId, hoveredEdgeId]);

  useEffect(() => {
    if (!isMapReady) return;
    const mapInstance = map.current;
    if (!mapInstance) return;

    const actorGeoJson = showArcs
      ? buildActorGeoJson(events, activeLinksEventId)
      : EMPTY_ACTOR_OVERLAY;

    (
      mapInstance.getSource('actor-vectors-source') as
        | mapboxgl.GeoJSONSource
        | undefined
    )?.setData(actorGeoJson.vectors);
    (
      mapInstance.getSource('actor-anchors-source') as
        | mapboxgl.GeoJSONSource
        | undefined
    )?.setData(actorGeoJson.anchors);
  }, [isMapReady, showArcs, events, activeLinksEventId]);

  useEffect(() => {
    if (!isMapReady) return;
    const mapInstance = map.current;
    if (!mapInstance) return;

    const filter = relationshipFilterExpression(
      enabledRelationshipTypes,
      hoveredRelationshipType,
    );
    for (const layer of [
      'hermes-relationship-arcs',
      'hermes-relationship-arcs-active',
    ]) {
      if (mapInstance.getLayer(layer)) {
        mapInstance.setFilter(layer, filter);
      }
    }
  }, [isMapReady, enabledRelationshipTypes, hoveredRelationshipType]);

  useEffect(() => {
    const mapInstance = map.current;
    if (!mapInstance || focusRequest === null) return;

    const flyToCitation = () => {
      mapInstance.flyTo({
        center: focusRequest.lngLat,
        zoom: Math.max(mapInstance.getZoom(), 6),
        duration: 1200,
        essential: true,
      });
    };

    if (mapInstance.isStyleLoaded()) {
      flyToCitation();
    } else {
      mapInstance.once('load', flyToCitation);
    }
  }, [focusRequest]);

  // Toggle base layer visibility based on mode.
  // NOTE: We intentionally do NOT use map.isStyleLoaded() here. That returns false
  // whenever tiles are in flight (e.g. after panning), even though the style and
  // layers are fully registered. Since TlPanel only mounts after map.on('load'),
  // we know layers exist - guard with getLayer() in the loop instead.
  useEffect(() => {
    const mapInstance = map.current;
    if (!mapInstance) return;
    const visibility = isTimelineMode ? 'none' : 'visible';
    const relationshipVisibility =
      !isTimelineMode && showRelationships ? 'visible' : 'none';
    const actorVisibility = !isTimelineMode && showArcs ? 'visible' : 'none';

    [
      'hermes-clusters',
      'hermes-cluster-count',
      'hermes-unclustered-point',
      'hermes-story-pin-count',
      'hermes-cited-points',
    ].forEach((layer) => {
      if (mapInstance.getLayer(layer)) {
        mapInstance.setLayoutProperty(layer, 'visibility', visibility);
      }
    });

    [
      'hermes-relationship-arcs',
      'hermes-relationship-arcs-active',
      'hermes-relationship-partners',
    ].forEach((layer) => {
      if (mapInstance.getLayer(layer)) {
        mapInstance.setLayoutProperty(
          layer,
          'visibility',
          relationshipVisibility,
        );
      }
    });

    ['hermes-actor-vectors', 'hermes-actor-anchors'].forEach((layer) => {
      if (mapInstance.getLayer(layer)) {
        mapInstance.setLayoutProperty(layer, 'visibility', actorVisibility);
      }
    });
  }, [isTimelineMode, showRelationships, showArcs, isMapReady]);

  return (
    <>
      <div ref={mapContainer} className="fixed inset-0 z-0 h-screen w-screen" />

      <MapHud
        events={events}
        isFetching={isLoading}
        relationships={relationships}
        zoom={zoom}
      />

      {relationshipHover !== null ? (
        <RelationshipTooltip info={relationshipHover} />
      ) : null}

      {isMapReady && !isTimelineMode && (
        <EventPopup
          map={map.current}
          onThreadOpen={onThreadChange}
          onExplore={onExploreEvent}
          popupInsets={popupInsets}
        />
      )}
      {isMapReady && !isTimelineMode && selectedEdge !== null ? (
        <ConnectionPanel
          edge={selectedEdge}
          hasRightPanel={threadId !== null}
          onClose={() => setSelectedEdgeId(null)}
          onFocus={(eventId, lngLat) => {
            setSelectedEdgeId(null);
            focusEvent(eventId, lngLat);
          }}
        />
      ) : null}
      {isMapReady && !isTimelineMode && clusterEvents !== null && (
        <ClusterList
          events={clusterEvents}
          hasRightPanel={threadId !== null}
          onClose={() => setClusterEvents(null)}
          onThreadOpen={(nextThreadId) => {
            setClusterEvents(null);
            setSelectedEdgeId(null);
            onThreadChange?.(nextThreadId);
          }}
          onSelect={(event) => {
            const lngLat: [number, number] = [event.longitude, event.latitude];
            setClusterEvents(null);
            setSelectedEdgeId(null);
            setSelectedId(event.id, lngLat);
            map.current?.easeTo({
              center: lngLat,
              duration: 400,
              easing: (t) => t,
            });
          }}
        />
      )}
      {isMapReady && !isTimelineMode && threadId !== null && (
        <StoryPanel
          map={map.current}
          threadId={threadId}
          onClose={() => onThreadChange?.(null)}
        />
      )}
      {isMapReady && isTimelineMode && <TlPanel map={map.current} />}

      {isLoading && !isTimelineMode && <EventsLoader />}
    </>
  );
}
