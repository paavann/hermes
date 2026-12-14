import { lazy, Suspense, useCallback, useState } from 'react';
import { useSearchParams } from 'react-router';
import type { LoaderFunctionArgs } from 'react-router';
import { getAuth } from '@clerk/react-router/server';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';

import type { ChatEventContext } from '@hermes/chat';
import { HermesWordmark } from '@hermes/ui-components';
import type { ChatSource } from '@hermes/util-types';

import { citedEventsFromSources } from '../components/map/cited-sources';
import type { Route } from './+types/map';

export async function loader(args: LoaderFunctionArgs) {
  const { userId } = await getAuth(args);
  return { userId: userId ?? null };
}

const queryClient = new QueryClient();

const MAP_CONFIG = {
  baseUrl: import.meta.env.VITE_BASE_URL,
  apiVer: import.meta.env.VITE_API_VER,
  mapboxToken: import.meta.env.VITE_MAPBOX_TOKEN,
};

export const meta: Route.MetaFunction = () => [
  { title: 'Hermes — Live Intelligence Map' },
  { name: 'description', content: 'Real-time geospatial news intelligence. Monitor global events as they unfold.' },
];

/**
 * Dynamic client-only boundary for MapView, ChatPanel, and their providers.
 * Shielding @hermes/map and @hermes/chat behind React.lazy ensures Mapbox GL JS
 * and browser-only chat APIs are never evaluated in Node.js server environments
 * during SSR.
 */
const DynamicMapContainer = lazy(async () => {
  const [
    { MapView, MapConfigProvider, useMapStore },
    { ChatConfigProvider, ChatPanel, useChatStore },
  ] = await Promise.all([import('@hermes/map'), import('@hermes/chat')]);

  function MapWithChat(): React.JSX.Element {
    const viewport = useMapStore((state) => state.viewport);
    const isTimelineMode = useMapStore((state) => state.isTlMode);
    const isChatOpen = useChatStore((state) => state.isOpen);
    const setChatOpen = useChatStore((state) => state.setOpen);
    const focusEvent = useMapStore((state) => state.focusEvent);
    const setTlMode = useMapStore((state) => state.setTlMode);
    const setCitedEvents = useMapStore((state) => state.setCitedEvents);
    const [pinnedEvent, setPinnedEvent] = useState<ChatEventContext | null>(
      null,
    );
    const [searchParams, setSearchParams] = useSearchParams();
    const threadId = searchParams.get('thread');
    const isChatHidden = isTimelineMode || threadId !== null;
    const popupInsets = {
      left: isChatHidden ? 0 : isChatOpen ? 400 : 48,
      right: !isTimelineMode && threadId !== null ? 384 : 0,
    };

    const handleThreadChange = useCallback(
      (nextThreadId: string | null) => {
        setSearchParams(
          (previous) => {
            const next = new URLSearchParams(previous);
            if (nextThreadId === null) {
              next.delete('thread');
            } else {
              next.set('thread', nextThreadId);
            }
            return next;
          },
          { replace: true },
        );
      },
      [setSearchParams],
    );

    const handleSources = useCallback(
      (sources: ChatSource[]) => {
        setCitedEvents(citedEventsFromSources(sources));
      },
      [setCitedEvents],
    );

    const handleCitationActivate = useCallback(
      (source: ChatSource) => {
        if (source.event_id === null) {
          return;
        }
        if (source.kind === 'timeline') {
          setTlMode(true, source.event_id);
        }
        if (source.latitude !== null && source.longitude !== null) {
          focusEvent(source.event_id, [source.longitude, source.latitude]);
        }
      },
      [focusEvent, setTlMode],
    );

    const handleExploreEvent = useCallback(
      (event: ChatEventContext) => {
        setPinnedEvent(event);
        setChatOpen(true);
      },
      [setChatOpen],
    );

    const handleDetachContext = useCallback(() => {
      setPinnedEvent(null);
    }, []);

    return (
      <MapConfigProvider config={MAP_CONFIG}>
        <ChatConfigProvider
          config={{ baseUrl: MAP_CONFIG.baseUrl, apiVer: MAP_CONFIG.apiVer }}
        >
          <MapView
            threadId={threadId}
            onThreadChange={handleThreadChange}
            onExploreEvent={handleExploreEvent}
            popupInsets={popupInsets}
          />
          <div hidden={isChatHidden}>
            <ChatPanel
              autoScope={{ event: pinnedEvent, viewport }}
              onSources={handleSources}
              onCitationActivate={handleCitationActivate}
              onDetachContext={handleDetachContext}
            />
          </div>
        </ChatConfigProvider>
      </MapConfigProvider>
    );
  }

  return {
    default: MapWithChat,
  };
});

/**
 * Minimal loading screen displayed during SSR hydration
 * and while Mapbox GL JS initializes.
 */
export function MapLoadingFallback(): React.JSX.Element {
  return (
    <div
      className="relative flex h-dvh w-full select-none items-center justify-center overflow-hidden bg-black font-mono"
      role="status"
      aria-live="polite"
    >
      <div
        className="pointer-events-none absolute inset-0 bg-grid-hud opacity-50"
        aria-hidden="true"
      />

      <div className="relative flex flex-col items-center gap-5">
        <HermesWordmark className="w-40 text-bone/35" />
        <div className="text-[10px] uppercase tracking-[0.24em] text-slate-muted">
          <span>LOADING LIVE MAP</span>
        </div>
        <div className="h-px w-48 overflow-hidden bg-border-subtle" aria-hidden="true">
          <div className="h-full w-1/3 animate-pulse bg-neon-blue" />
        </div>
      </div>
    </div>
  );
}

export function HydrateFallback(): React.JSX.Element {
  return <MapLoadingFallback />;
}

export default function MapRoute(): React.JSX.Element {
  return (
    <QueryClientProvider client={queryClient}>
      <main className="relative w-full h-dvh overflow-hidden bg-black">
        <Suspense fallback={<MapLoadingFallback />}>
          <DynamicMapContainer />
        </Suspense>
      </main>
    </QueryClientProvider>
  );
}

