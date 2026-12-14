import { create } from 'zustand';

import type { EventRelationshipType } from '@hermes/util-types';

export interface BoundingBox {
  north: number;
  south: number;
  east: number;
  west: number;
}

export interface CitedEvent {
  id: string;
  latitude: number;
  longitude: number;
  category_color?: string | null;
}

export interface FocusRequest {
  eventId: string;
  lngLat: [number, number];
  nonce: number;
}

const ALL_RELATIONSHIP_TYPES: EventRelationshipType[] = [
  'CAUSED',
  'FOLLOW_UP',
  'REACTION',
  'RELATED',
];

interface MapState {
  selectedEventId: string | null;
  selectedEventLngLat: [number, number] | null;
  viewport: BoundingBox | null;
  isTlMode: boolean;
  tlTargetId: string | null;
  citedEvents: CitedEvent[];
  focusRequest: FocusRequest | null;
  showRelationships: boolean;
  showArcs: boolean;
  showDensity: boolean;
  showAllEdges: boolean;
  enabledRelationshipTypes: EventRelationshipType[];
  hoveredRelationshipType: EventRelationshipType | null;

  setSelectedEventId: (
    id: string | null,
    lngLat?: [number, number] | null,
  ) => void;
  setViewport: (viewport: BoundingBox) => void;
  setTlMode: (active: boolean, targetId?: string | null) => void;
  setCitedEvents: (events: CitedEvent[]) => void;
  focusEvent: (eventId: string, lngLat: [number, number]) => void;
  toggleRelationships: () => void;
  toggleArcs: () => void;
  toggleDensity: () => void;
  toggleAllEdges: () => void;
  toggleRelationshipType: (type: EventRelationshipType) => void;
  setHoveredRelationshipType: (type: EventRelationshipType | null) => void;
}

let focusNonce = 0;

export const useMapStore = create<MapState>((set) => ({
  selectedEventId: null,
  selectedEventLngLat: null,
  viewport: null,
  isTlMode: false,
  tlTargetId: null,
  citedEvents: [],
  focusRequest: null,
  showRelationships: true,
  showArcs: false,
  showDensity: false,
  showAllEdges: false,
  enabledRelationshipTypes: ALL_RELATIONSHIP_TYPES,
  hoveredRelationshipType: null,
  setSelectedEventId: (id, lngLat = null) =>
    set({ selectedEventId: id, selectedEventLngLat: lngLat }),
  setViewport: (viewport) => set({ viewport }),
  setTlMode: (active, targetId = null) =>
    set({ isTlMode: active, tlTargetId: targetId }),
  setCitedEvents: (citedEvents) => set({ citedEvents }),
  focusEvent: (eventId, lngLat) => {
    focusNonce += 1;
    set({
      focusRequest: { eventId, lngLat, nonce: focusNonce },
      selectedEventId: eventId,
      selectedEventLngLat: lngLat,
    });
  },
  toggleRelationships: () =>
    set((state) => ({ showRelationships: !state.showRelationships })),
  toggleArcs: () => set((state) => ({ showArcs: !state.showArcs })),
  toggleDensity: () => set((state) => ({ showDensity: !state.showDensity })),
  toggleAllEdges: () =>
    set((state) => ({ showAllEdges: !state.showAllEdges })),
  toggleRelationshipType: (type) =>
    set((state) => {
      const enabled = state.enabledRelationshipTypes.includes(type);
      return {
        enabledRelationshipTypes: enabled
          ? state.enabledRelationshipTypes.filter((item) => item !== type)
          : ALL_RELATIONSHIP_TYPES.filter(
              (item) =>
                item === type || state.enabledRelationshipTypes.includes(item),
            ),
      };
    }),
  setHoveredRelationshipType: (hoveredRelationshipType) =>
    set({ hoveredRelationshipType }),
}));
