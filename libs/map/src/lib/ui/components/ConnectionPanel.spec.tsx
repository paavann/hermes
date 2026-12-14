import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import type { MapRelationshipEdgeResponse } from '@hermes/util-types';

import { ConnectionPanel } from './ConnectionPanel';

const EDGE: MapRelationshipEdgeResponse = {
  id: 'edge-1',
  source_event_id: 'event-a',
  target_event_id: 'event-b',
  source_headline: 'Washington announces sanctions',
  source_category: 'ECONOMY',
  source_category_color: '#38bdf8',
  source_location_name: 'Washington',
  source_country_code: 'US',
  source_latitude: 38.9,
  source_longitude: -77.03,
  target_headline: 'Singapore detains suspect',
  target_category: 'SECURITY',
  target_category_color: '#ffb454',
  target_location_name: 'Singapore',
  target_country_code: 'SG',
  target_latitude: 1.35,
  target_longitude: 103.82,
  relationship_type: 'FOLLOW_UP',
  confidence: 0.82,
  rationale: 'The detention follows the sanctions announcement.',
};

describe('ConnectionPanel', () => {
  it('renders endpoints, confidence, rationale, and focuses endpoints', () => {
    const onFocus = vi.fn();
    const onClose = vi.fn();

    render(<ConnectionPanel edge={EDGE} onFocus={onFocus} onClose={onClose} />);

    expect(screen.getByLabelText('Connection details')).toBeTruthy();
    expect(screen.getByText('FOLLOW_UP')).toBeTruthy();
    expect(screen.getByText('82%')).toBeTruthy();
    expect(
      screen.getByText('The detention follows the sanctions announcement.'),
    ).toBeTruthy();

    fireEvent.click(
      screen.getByRole('button', {
        name: 'Focus Washington announces sanctions',
      }),
    );
    expect(onFocus).toHaveBeenCalledWith('event-a', [-77.03, 38.9]);

    fireEvent.click(
      screen.getByRole('button', {
        name: 'Focus Singapore detains suspect',
      }),
    );
    expect(onFocus).toHaveBeenCalledWith('event-b', [103.82, 1.35]);

    fireEvent.click(
      screen.getByRole('button', { name: 'Close connection details' }),
    );
    expect(onClose).toHaveBeenCalled();
  });
});
