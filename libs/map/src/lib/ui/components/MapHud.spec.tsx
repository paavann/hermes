import { fireEvent, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import type {
  EventRelationshipType,
  MapEventResponse,
  MapRelationshipEdgeResponse,
} from '@hermes/util-types';

import { useMapStore } from '../../store/store';
import { MapHud } from './MapHud';

function makeEvent(
  id: string,
  category: string,
  color: string,
  latitude = 0,
  longitude = 0,
): MapEventResponse {
  return {
    id,
    ai_headline: `Headline ${id}`,
    category,
    category_color: color,
    location_name: null,
    latitude,
    longitude,
    importance_score: 50,
    verification_status: 'CORROBORATED',
    selection_tier: 'FILLER',
    impact_level: 'MODERATE',
    scope: 'LOCAL',
    event_time: null,
    article_count: 1,
    source_count: 1,
    family_count: 1,
    independent_origin_count: 1,
    thread_id: null,
  };
}

function makeRelationship(
  id: string,
  type: EventRelationshipType,
): MapRelationshipEdgeResponse {
  return {
    id,
    source_event_id: 'event-a',
    target_event_id: 'event-b',
    source_headline: 'Source',
    source_category: 'CONFLICT',
    source_category_color: '#ffb454',
    source_location_name: 'Loc A',
    source_country_code: 'US',
    source_latitude: 10,
    source_longitude: 20,
    target_headline: 'Target',
    target_category: 'CONFLICT',
    target_category_color: '#ffb454',
    target_location_name: 'Loc B',
    target_country_code: 'GB',
    target_latitude: 11,
    target_longitude: 21,
    relationship_type: type,
    confidence: 0.8,
    rationale: 'Linked',
  };
}

describe('MapHud', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-11-16T12:34:56Z'));
    useMapStore.setState({
      viewport: null,
      citedEvents: [],
      showRelationships: true,
      showArcs: false,
      showDensity: false,
      showAllEdges: false,
      enabledRelationshipTypes: ['CAUSED', 'FOLLOW_UP', 'REACTION', 'RELATED'],
      hoveredRelationshipType: null,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('renders identity, UTC clock, and zeroed telemetry before data arrives', () => {
    render(<MapHud events={[]} isFetching={false} />);

    expect(screen.getByText('HERMES')).toBeTruthy();
    expect(screen.queryByText('LIVE MAP')).toBeNull();
    expect(screen.getByText('12:34:56 UTC')).toBeTruthy();
    expect(screen.getByText('000')).toBeTruthy();
    expect(screen.getAllByText('——')).toHaveLength(2);
    expect(screen.getByText('AWAITING FEED')).toBeTruthy();
  });

  it('derives center coordinates, wraps longitude, and pads the event count', () => {
    useMapStore.setState({
      viewport: { north: 50, south: 30, east: 200, west: 170 },
    });
    const events = [makeEvent('a', 'ENVIRONMENT', '#22c55e', 40, 175)];

    render(<MapHud events={events} isFetching={false} />);

    expect(screen.getByText('40.00°N')).toBeTruthy();
    expect(screen.getByText('175.00°W')).toBeTruthy();
    expect(screen.getByText('001')).toBeTruthy();
  });

  it('counts and legends only events inside the current viewport', () => {
    useMapStore.setState({
      viewport: { north: 10, south: -10, east: 10, west: -10 },
    });
    const events = [
      makeEvent('inside', 'CONFLICT', '#ffb454', 0, 0),
      makeEvent('outside', 'HEALTH', '#f472b6', 40, 40),
    ];

    render(<MapHud events={events} isFetching={false} />);

    expect(screen.getByText('001')).toBeTruthy();
    expect(screen.getByTitle('CONFLICT')).toBeTruthy();
    expect(screen.queryByTitle('HEALTH')).toBeNull();
  });

  it('formats southern and western hemispheres with negative values', () => {
    useMapStore.setState({
      viewport: { north: -10, south: -30, east: -160, west: -170 },
    });

    render(<MapHud events={[]} isFetching={false} />);

    expect(screen.getByText('20.00°S')).toBeTruthy();
    expect(screen.getByText('165.00°W')).toBeTruthy();
  });

  it('deduplicates categories and shows at most four legend entries', () => {
    const events = [
      makeEvent('a', 'ENVIRONMENT', '#22c55e'),
      makeEvent('b', 'ENVIRONMENT', '#22c55e'),
      makeEvent('c', 'CONFLICT', '#ffb454'),
      makeEvent('d', 'HEALTH', '#f472b6'),
      makeEvent('e', 'ECONOMY', '#38bdf8'),
      makeEvent('f', 'TECH', '#a78bfa'),
    ];

    render(<MapHud events={events} isFetching={false} />);

    expect(screen.getByText('006')).toBeTruthy();
    expect(screen.getByTitle('ENVIRONMENT')).toBeTruthy();
    expect(screen.getByTitle('CONFLICT')).toBeTruthy();
    expect(screen.getByTitle('HEALTH')).toBeTruthy();
    expect(screen.getByTitle('ECONOMY')).toBeTruthy();
    expect(screen.queryByTitle('TECH')).toBeNull();
    expect(screen.queryByText('AWAITING FEED')).toBeNull();
  });

  it('expands the category legend to six entries while density is active', () => {
    useMapStore.setState({ showDensity: true });
    const events = [
      makeEvent('a', 'ENVIRONMENT', '#22c55e'),
      makeEvent('b', 'ENVIRONMENT', '#22c55e'),
      makeEvent('c', 'CONFLICT', '#ffb454'),
      makeEvent('d', 'HEALTH', '#f472b6'),
      makeEvent('e', 'ECONOMY', '#38bdf8'),
      makeEvent('f', 'TECH', '#a78bfa'),
      makeEvent('g', 'SCIENCE', '#a3e635'),
    ];

    render(<MapHud events={events} isFetching={false} />);

    expect(screen.getByTitle('TECH')).toBeTruthy();
    expect(screen.getByTitle('SCIENCE')).toBeTruthy();
    expect(screen.getByLabelText('Category legend').children).toHaveLength(6);
  });

  it('clears its clock interval on unmount', () => {
    const clearIntervalSpy = vi.spyOn(globalThis, 'clearInterval');
    const { unmount } = render(<MapHud events={[]} isFetching={false} />);

    unmount();

    expect(clearIntervalSpy).toHaveBeenCalled();
  });

  it('renders connections, all-edges override, arcs, and a counted type legend', () => {
    render(
      <MapHud
        events={[]}
        isFetching={false}
        relationships={[
          makeRelationship('r1', 'CAUSED'),
          makeRelationship('r2', 'CAUSED'),
          makeRelationship('r3', 'REACTION'),
        ]}
      />,
    );

    const connections = screen.getByRole('button', {
      name: /toggle event relationship links/i,
    });
    expect(connections.textContent).toContain('CONNECTIONS');
    expect(connections.getAttribute('aria-pressed')).toBe('true');

    const allEdges = screen.getByRole('button', {
      name: /toggle all relationship edges/i,
    });
    expect(allEdges.textContent).toContain('ALL EDGES');
    expect(allEdges.getAttribute('aria-pressed')).toBe('false');

    const arcs = screen.getByRole('button', {
      name: /toggle all actor-to-event arcs/i,
    });
    expect(arcs.textContent).toContain('ARCS');
    expect(arcs.getAttribute('aria-pressed')).toBe('false');

    const density = screen.getByRole('button', {
      name: /toggle category density heatmap/i,
    });
    expect(density.textContent).toContain('DENSITY');
    expect(density.getAttribute('aria-pressed')).toBe('false');

    expect(screen.getByLabelText('Relationship link legend')).toBeTruthy();
    expect(screen.getByTitle('CAUSED — 2 links')).toBeTruthy();
    expect(screen.getByTitle('FOLLOW UP — 0 links')).toBeTruthy();
    expect(screen.getByTitle('REACTION — 1 links')).toBeTruthy();
    expect(screen.getByTitle('RELATED — 0 links')).toBeTruthy();
    expect(screen.queryByText('ACTOR')).toBeNull();
  });

  it('hides the all-edges override above the corridor threshold', () => {
    render(<MapHud events={[]} isFetching={false} zoom={6} />);

    expect(
      screen.queryByRole('button', {
        name: /toggle all relationship edges/i,
      }),
    ).toBeNull();
  });

  it('toggles connections, arcs, density, and the all-edges override', () => {
    render(<MapHud events={[]} isFetching={false} />);

    const connections = screen.getByRole('button', {
      name: /toggle event relationship links/i,
    });
    const arcs = screen.getByRole('button', {
      name: /toggle all actor-to-event arcs/i,
    });
    const density = screen.getByRole('button', {
      name: /toggle category density heatmap/i,
    });

    fireEvent.click(connections);
    expect(useMapStore.getState().showRelationships).toBe(false);
    expect(connections.getAttribute('aria-pressed')).toBe('false');
    expect(screen.queryByLabelText('Relationship link legend')).toBeNull();
    expect(
      screen.queryByRole('button', {
        name: /toggle all relationship edges/i,
      }),
    ).toBeNull();

    fireEvent.click(arcs);
    expect(useMapStore.getState().showArcs).toBe(true);
    expect(arcs.getAttribute('aria-pressed')).toBe('true');

    fireEvent.click(density);
    expect(useMapStore.getState().showDensity).toBe(true);
    expect(density.getAttribute('aria-pressed')).toBe('true');
    expect(useMapStore.getState().showArcs).toBe(true);

    fireEvent.click(connections);
    expect(useMapStore.getState().showRelationships).toBe(true);
    const allEdges = screen.getByRole('button', {
      name: /toggle all relationship edges/i,
    });
    fireEvent.click(allEdges);
    expect(useMapStore.getState().showAllEdges).toBe(true);
    expect(allEdges.getAttribute('aria-pressed')).toBe('true');
  });

  it('filters relationship types and previews hovered types', () => {
    render(<MapHud events={[]} isFetching={false} />);

    const caused = screen.getByRole('button', {
      name: /toggle caused relationship links/i,
    });
    expect(caused.getAttribute('aria-pressed')).toBe('true');

    fireEvent.click(caused);
    expect(useMapStore.getState().enabledRelationshipTypes).not.toContain(
      'CAUSED',
    );
    expect(caused.getAttribute('aria-pressed')).toBe('false');

    fireEvent.mouseOver(caused);
    expect(useMapStore.getState().hoveredRelationshipType).toBe('CAUSED');
    fireEvent.mouseOut(caused);
    expect(useMapStore.getState().hoveredRelationshipType).toBeNull();

    fireEvent.click(caused);
    expect(useMapStore.getState().enabledRelationshipTypes).toContain('CAUSED');
  });
});
