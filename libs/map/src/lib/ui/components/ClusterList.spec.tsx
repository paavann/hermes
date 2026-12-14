import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import type { MapEventResponse } from '@hermes/util-types';

import { ClusterList } from './ClusterList';

function makeEvent(
  id: string,
  headline: string,
  overrides: Partial<MapEventResponse> = {},
): MapEventResponse {
  return {
    id,
    ai_headline: headline,
    category: 'CONFLICT',
    category_color: '#ef4444',
    location_name: 'Pyongyang',
    latitude: 39.03,
    longitude: 125.75,
    importance_score: 44,
    verification_status: 'CORROBORATED',
    selection_tier: 'PRIMARY',
    impact_level: 'MAJOR',
    scope: 'CITY',
    event_time: '2026-11-25T10:00:00Z',
    article_count: 2,
    source_count: 2,
    family_count: 2,
    independent_origin_count: 2,
    thread_id: null,
    thread_name: null,
    ...overrides,
  };
}

describe('ClusterList', () => {
  it('groups events into stories, sums story links, and opens the story', () => {
    const onSelect = vi.fn();
    const onClose = vi.fn();
    const onThreadOpen = vi.fn();

    render(
      <ClusterList
        events={[
          makeEvent('e1', 'North Korea orders embassy closure', {
            thread_id: 'thread-1',
            thread_name: 'Embassy standoff',
            relationship_count: 2,
            importance_score: 70,
          }),
          makeEvent('e2', 'Foreign ministry issues statement', {
            thread_id: 'thread-1',
            thread_name: 'Embassy standoff',
            relationship_count: 1,
            importance_score: 60,
          }),
          makeEvent('e3', 'Routine weather brief', {
            relationship_count: 0,
            importance_score: 30,
          }),
        ]}
        onSelect={onSelect}
        onClose={onClose}
        onThreadOpen={onThreadOpen}
      />,
    );

    expect(screen.getByText('AREA // 1 STORY · 3 EVENTS')).toBeTruthy();
    expect(screen.getByText('Embassy standoff')).toBeTruthy();
    expect(screen.getByText('02 EVENTS')).toBeTruthy();
    expect(screen.getByText('3 LINKS')).toBeTruthy();
    expect(screen.getByText('UNTHREADED EVENTS')).toBeTruthy();
    expect(screen.getByText('NO STORY THREAD')).toBeTruthy();
    expect(screen.getByText('01 EVENT')).toBeTruthy();

    fireEvent.click(screen.getByText('North Korea orders embassy closure'));
    expect(onSelect).toHaveBeenCalledWith(
      expect.objectContaining({ id: 'e1' }),
    );

    fireEvent.click(
      screen.getByRole('button', {
        name: 'Open story: Embassy standoff',
      }),
    );
    expect(onThreadOpen).toHaveBeenCalledWith('thread-1');
  });

  it('reports no story when an area holds only unthreaded events', () => {
    render(
      <ClusterList
        events={[
          makeEvent('e1', 'Fort Hood shooting'),
          makeEvent('e2', 'Medicare fraud case'),
        ]}
        onSelect={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('AREA // NO STORY · 2 EVENTS')).toBeTruthy();
    expect(screen.getByText('UNTHREADED EVENTS')).toBeTruthy();
    expect(screen.getAllByText('NO STORY THREAD')).toHaveLength(1);
  });

  it('previews three incidents and expands a story inline', () => {
    render(
      <ClusterList
        events={[
          makeEvent('e1', 'Incident one', {
            thread_id: 'thread-1',
            thread_name: 'Long story',
          }),
          makeEvent('e2', 'Incident two', {
            thread_id: 'thread-1',
            thread_name: 'Long story',
          }),
          makeEvent('e3', 'Incident three', {
            thread_id: 'thread-1',
            thread_name: 'Long story',
          }),
          makeEvent('e4', 'Incident four', {
            thread_id: 'thread-1',
            thread_name: 'Long story',
          }),
        ]}
        onSelect={vi.fn()}
        onClose={vi.fn()}
      />,
    );

    expect(screen.getByText('Incident three')).toBeTruthy();
    expect(screen.queryByText('Incident four')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /show all \(4\)/i }));

    expect(screen.getByText('Incident four')).toBeTruthy();
    expect(screen.getByRole('button', { name: /collapse/i })).toBeTruthy();
  });
});
