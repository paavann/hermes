import type { ExpressionSpecification } from 'mapbox-gl';
import type { FeatureCollection } from 'geojson';

import type { MapEventResponse } from '@hermes/util-types';

const DEFAULT_DENSITY_COLOR = '#6b7280';

export interface DensityCategory {
  readonly category: string;
  readonly color: string;
  readonly count: number;
}

interface CategoryAccumulator {
  color: string;
  count: number;
}

function isHexColor(value: string): boolean {
  return /^#[0-9a-f]{6}$/i.test(value);
}

function normalizeHex(color: string): string {
  return isHexColor(color) ? color : DEFAULT_DENSITY_COLOR;
}

function rgbChannels(hex: string): [number, number, number] {
  const safe = normalizeHex(hex);
  return [
    Number.parseInt(safe.slice(1, 3), 16),
    Number.parseInt(safe.slice(3, 5), 16),
    Number.parseInt(safe.slice(5, 7), 16),
  ];
}

function toHex(value: number): string {
  return Math.max(0, Math.min(255, Math.round(value)))
    .toString(16)
    .padStart(2, '0');
}

export function withAlpha(hex: string, alpha: number): string {
  const [red, green, blue] = rgbChannels(hex);
  return `rgba(${red}, ${green}, ${blue}, ${alpha})`;
}

export function lightenHex(hex: string, amount: number): string {
  const [red, green, blue] = rgbChannels(hex);
  const mix = (channel: number): number =>
    channel + (255 - channel) * Math.max(0, Math.min(1, amount));
  return `#${toHex(mix(red))}${toHex(mix(green))}${toHex(mix(blue))}`;
}

/**
 * Unique categories ordered by frequency descending, then name. Frequent
 * categories paint first so smaller signals stay legible on top of them.
 */
export function densityCategories(
  events: readonly MapEventResponse[],
): DensityCategory[] {
  const categories = new Map<string, CategoryAccumulator>();
  for (const event of events) {
    const existing = categories.get(event.category);
    if (existing === undefined) {
      categories.set(event.category, {
        color: normalizeHex(event.category_color),
        count: 1,
      });
    } else {
      existing.count += 1;
    }
  }
  return Array.from(categories.entries(), ([category, data]) => ({
    category,
    color: data.color,
    count: data.count,
  })).sort(
    (left, right) =>
      right.count - left.count || left.category.localeCompare(right.category),
  );
}

export function densityLayerId(category: string): string {
  const slug = category
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '');
  return `hermes-density-${slug.length > 0 ? slug : 'other'}`;
}

export function buildDensityGeoJson(
  events: readonly MapEventResponse[],
): FeatureCollection {
  return {
    type: 'FeatureCollection',
    features: events.map((event) => ({
      type: 'Feature',
      geometry: {
        type: 'Point',
        coordinates: [event.longitude, event.latitude],
      },
      properties: {
        id: event.id,
        category: event.category,
        importance_score: event.importance_score,
        article_count: event.article_count,
      },
    })),
  };
}

/**
 * Per-category heat ramp: transparent at low density, the category hue through
 * the middle, and a lightened core where coverage concentrates.
 */
export function densityColorExpression(color: string): ExpressionSpecification {
  const safe = normalizeHex(color);
  return [
    'interpolate',
    ['linear'],
    ['heatmap-density'],
    0,
    'rgba(0, 0, 0, 0)',
    0.12,
    withAlpha(safe, 0.26),
    0.35,
    withAlpha(safe, 0.62),
    0.65,
    withAlpha(safe, 0.9),
    1,
    lightenHex(safe, 0.45),
  ];
}
