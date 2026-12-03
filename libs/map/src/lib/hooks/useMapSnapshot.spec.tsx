import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, renderHook, waitFor } from '@testing-library/react';
import axios from 'axios';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type { MapSnapshotResponse } from '@hermes/util-types';

import { MapConfigProvider } from '../config-context';
import type { MapConfig } from '../config-context';
import { useMapStore } from '../store/store';
import { useMapSnapshot } from './useMapSnapshot';

vi.mock('axios', () => ({
  default: {
    get: vi.fn(),
  },
}));

const CONFIG: MapConfig = {
  baseUrl: 'https://api.hermes.test',
  apiVer: 'v2',
  mapboxToken: 'pk.test-token',
};

const getMock = vi.mocked(axios.get);

const SNAPSHOT: MapSnapshotResponse = {
  version: 'abc123',
  generated_at: '2026-12-02T11:00:00Z',
  events: [],
  relationships: [],
  truncated: false,
};

function createWrapper(client: QueryClient) {
  return function Wrapper({
    children,
  }: {
    children: React.ReactNode;
  }): React.JSX.Element {
    return (
      <MapConfigProvider config={CONFIG}>
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      </MapConfigProvider>
    );
  };
}

function renderSnapshot(): ReturnType<
  typeof renderHook<ReturnType<typeof useMapSnapshot>, unknown>
> {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return renderHook(() => useMapSnapshot(), {
    wrapper: createWrapper(client),
  });
}

describe('useMapSnapshot', () => {
  beforeEach(() => {
    getMock.mockReset();
    useMapStore.setState({ viewport: null });
  });

  it('fetches the world snapshot from the injected API config', async () => {
    getMock.mockResolvedValue({ data: SNAPSHOT });

    const { result } = renderSnapshot();

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    expect(getMock).toHaveBeenCalledTimes(1);
    expect(getMock).toHaveBeenCalledWith(
      'https://api.hermes.test/api/v2/events/snapshot',
    );
    expect(result.current.data).toEqual(SNAPSHOT);
  });

  it('does not refetch when the viewport changes', async () => {
    getMock.mockResolvedValue({ data: SNAPSHOT });

    const { result } = renderSnapshot();

    await waitFor(() => expect(result.current.isSuccess).toBe(true));

    act(() => {
      useMapStore.setState({
        viewport: { north: 10, south: 0, east: 10, west: 0 },
      });
    });

    expect(getMock).toHaveBeenCalledTimes(1);
  });

  it('surfaces transport failures as query errors', async () => {
    getMock.mockRejectedValue(new Error('network down'));

    const { result } = renderSnapshot();

    await waitFor(() => expect(result.current.isError).toBe(true));

    expect(result.current.data).toBeUndefined();
  });
});
