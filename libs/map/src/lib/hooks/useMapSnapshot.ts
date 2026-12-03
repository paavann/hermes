import { useQuery } from '@tanstack/react-query';
import axios from 'axios';

import type { UseQueryResult } from '@tanstack/react-query';
import type { MapSnapshotResponse } from '@hermes/util-types';

import { useMapConfig } from '../config-context';

export const MAP_SNAPSHOT_STALE_TIME_MS = 15 * 60 * 1000;

export function useMapSnapshot(): UseQueryResult<MapSnapshotResponse> {
  const config = useMapConfig();

  return useQuery({
    queryKey: ['map-snapshot'],
    queryFn: async (): Promise<MapSnapshotResponse> => {
      const url = `${config.baseUrl}/api/${config.apiVer}/events/snapshot`;
      const res = await axios.get<MapSnapshotResponse>(url);
      return res.data;
    },
    staleTime: MAP_SNAPSHOT_STALE_TIME_MS,
    gcTime: 60 * 60 * 1000,
    refetchOnWindowFocus: false,
    refetchInterval: MAP_SNAPSHOT_STALE_TIME_MS,
  });
}
