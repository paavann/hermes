import type { Feature, FeatureCollection, LineString } from 'geojson';

import type {
  EventRelationshipType,
  MapRelationshipEdgeResponse,
} from '@hermes/util-types';

import { greatCircleSegments } from './relationship-geojson';

const DEG_TO_RAD = Math.PI / 180;
const RAD_TO_DEG = 180 / Math.PI;

const TYPE_PRIORITY: readonly EventRelationshipType[] = [
  'CAUSED',
  'FOLLOW_UP',
  'REACTION',
  'RELATED',
];

/** Below this zoom the map bundles relationships into country-pair corridors. */
export const CORRIDOR_MAX_ZOOM = 4.5;

export interface RelationshipCorridorProperties {
  id: string;
  is_corridor: boolean;
  relationship_type: EventRelationshipType;
  relationship_types: EventRelationshipType[];
  confidence: number;
  edge_count: number;
  country_a: string | null;
  country_b: string | null;
  source_headline: string | null;
  target_headline: string | null;
}

interface CorridorAccumulator {
  readonly id: string;
  readonly countryA: string;
  readonly countryB: string;
  count: number;
  confidenceTotal: number;
  readonly typeCounts: Map<EventRelationshipType, number>;
  readonly sourceLngs: number[];
  readonly sourceLats: number[];
  readonly targetLngs: number[];
  readonly targetLats: number[];
}

function normalizeCountry(code: string | null | undefined): string | null {
  if (typeof code !== 'string') return null;
  const normalized = code.trim().toUpperCase();
  return normalized.length === 2 ? normalized : null;
}

function circularMean(values: readonly number[]): number {
  let sinTotal = 0;
  let cosTotal = 0;
  for (const value of values) {
    const radians = value * DEG_TO_RAD;
    sinTotal += Math.sin(radians);
    cosTotal += Math.cos(radians);
  }
  return Math.atan2(sinTotal, cosTotal) * RAD_TO_DEG;
}

function linearMean(values: readonly number[]): number {
  if (values.length === 0) return 0;
  return values.reduce((sum, value) => sum + value, 0) / values.length;
}

function dominantType(
  typeCounts: ReadonlyMap<EventRelationshipType, number>,
): EventRelationshipType {
  let winner: EventRelationshipType = 'RELATED';
  let winnerCount = -1;
  for (const type of TYPE_PRIORITY) {
    const count = typeCounts.get(type) ?? 0;
    if (count > winnerCount) {
      winner = type;
      winnerCount = count;
    }
  }
  return winner;
}

function corridorFeature(
  corridor: CorridorAccumulator,
): Feature<LineString, RelationshipCorridorProperties> {
  const properties: RelationshipCorridorProperties = {
    id: corridor.id,
    is_corridor: true,
    relationship_type: dominantType(corridor.typeCounts),
    relationship_types: Array.from(corridor.typeCounts.keys()),
    confidence: corridor.confidenceTotal / corridor.count,
    edge_count: corridor.count,
    country_a: corridor.countryA,
    country_b: corridor.countryB,
    source_headline: null,
    target_headline: null,
  };

  const source: [number, number] = [
    circularMean(corridor.sourceLngs),
    linearMean(corridor.sourceLats),
  ];
  const target: [number, number] = [
    circularMean(corridor.targetLngs),
    linearMean(corridor.targetLats),
  ];

  return {
    type: 'Feature',
    geometry: {
      type: 'LineString',
      coordinates: [source, target],
    },
    properties,
  };
}

function fallbackFeature(
  edge: MapRelationshipEdgeResponse,
): Feature<LineString, RelationshipCorridorProperties>[] {
  const properties: RelationshipCorridorProperties = {
    id: edge.id,
    is_corridor: false,
    relationship_type: edge.relationship_type,
    relationship_types: [edge.relationship_type],
    confidence: edge.confidence,
    edge_count: 1,
    country_a: normalizeCountry(edge.source_country_code),
    country_b: normalizeCountry(edge.target_country_code),
    source_headline: edge.source_headline,
    target_headline: edge.target_headline,
  };

  return greatCircleSegments(
    [edge.source_longitude, edge.source_latitude],
    [edge.target_longitude, edge.target_latitude],
  ).map((coordinates) => ({
    type: 'Feature',
    geometry: {
      type: 'LineString',
      coordinates,
    },
    properties,
  }));
}

/**
 * Aggregate individual relationship edges into country-pair corridors for the
 * low-zoom LOD. Edges without resolvable countries stay individual so they are
 * never smeared across unrelated geography.
 */
export function buildRelationshipCorridors(
  edges: readonly MapRelationshipEdgeResponse[],
): FeatureCollection<LineString, RelationshipCorridorProperties> {
  const corridors = new Map<string, CorridorAccumulator>();
  const fallback: Feature<LineString, RelationshipCorridorProperties>[] = [];

  for (const edge of edges) {
    const sourceCountry = normalizeCountry(edge.source_country_code);
    const targetCountry = normalizeCountry(edge.target_country_code);

    if (sourceCountry === null || targetCountry === null) {
      fallback.push(...fallbackFeature(edge));
      continue;
    }

    const countryA =
      sourceCountry <= targetCountry ? sourceCountry : targetCountry;
    const countryB =
      sourceCountry <= targetCountry ? targetCountry : sourceCountry;
    const key = `${countryA}:${countryB}`;
    let corridor = corridors.get(key);

    if (corridor === undefined) {
      corridor = {
        id: `corridor:${key}`,
        countryA,
        countryB,
        count: 0,
        confidenceTotal: 0,
        typeCounts: new Map<EventRelationshipType, number>(),
        sourceLngs: [],
        sourceLats: [],
        targetLngs: [],
        targetLats: [],
      };
      corridors.set(key, corridor);
    }

    corridor.count += 1;
    corridor.confidenceTotal += edge.confidence;
    corridor.typeCounts.set(
      edge.relationship_type,
      (corridor.typeCounts.get(edge.relationship_type) ?? 0) + 1,
    );
    corridor.sourceLngs.push(edge.source_longitude);
    corridor.sourceLats.push(edge.source_latitude);
    corridor.targetLngs.push(edge.target_longitude);
    corridor.targetLats.push(edge.target_latitude);
  }

  return {
    type: 'FeatureCollection',
    features: [...Array.from(corridors.values(), corridorFeature), ...fallback],
  };
}
