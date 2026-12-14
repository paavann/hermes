import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

import type {
  ChatBoundingBox,
  ChatDoneEvent,
  ChatSource,
  ChatStreamEvent,
} from '@hermes/util-types';

import { ChatConfigProvider } from '../config-context';
import { createThreadId, useChatStore } from '../store/chat-store';
import type { ChatEventContext } from '../types/chat-context.types';
import type { StreamChatOptions } from '../types/sse.types';
import { buildMapContext, useChat } from './use-chat';
import type { AutoScope, ChatStreamFn } from './use-chat';

const viewport: ChatBoundingBox = {
  north: 60,
  south: 30,
  east: 60,
  west: 20,
};

const eventSource: ChatSource = {
  kind: 'event',
  id: 'E1',
  event_id: '3fa85f64-5717-4562-b3fc-2c963f66afa6',
  title: 'Ceasefire talks resume in Geneva',
  url: null,
  source_name: null,
  published_at: null,
  retrieved_at: null,
  latitude: 46.2044,
  longitude: 6.1432,
  is_external: false,
  snippet: null,
};

const webSource: ChatSource = {
  kind: 'web',
  id: 'W1',
  event_id: null,
  title: 'Regional update',
  url: 'https://news.example.com/update',
  source_name: 'news.example.com',
  published_at: null,
  retrieved_at: '2026-11-08T09:00:00Z',
  latitude: null,
  longitude: null,
  is_external: true,
  snippet: null,
};

const articleSource: ChatSource = {
  kind: 'article',
  id: 'A1',
  event_id: null,
  title: 'Talks resume',
  url: 'https://example.com/talks',
  source_name: 'Example News',
  published_at: null,
  retrieved_at: null,
  latitude: null,
  longitude: null,
  is_external: false,
  snippet: null,
};

const done: ChatDoneEvent = {
  type: 'done',
  scope: { type: 'viewport', bbox: viewport },
  provenance: {
    events: 1,
    articles: 0,
    timeline_nodes: 0,
    web: 0,
    background: false,
    grounding: [],
  },
  coverage: {
    level: 'sufficient',
    result_count: 1,
    best_semantic_similarity: 0.8,
    best_lexical_rank: 1,
    newest_age_hours: 2,
    recency_stale: false,
  },
  usage: { prompt_tokens: 10, completion_tokens: 5, total_tokens: 15 },
  web_used: false,
  degraded: [],
};

const attachedEvent: ChatEventContext = {
  id: '3fa85f64-5717-4562-b3fc-2c963f66afa6',
  headline: 'CEASEFIRE TALKS RESUME IN GENEVA',
  category: 'DIPLOMACY',
  location: 'Geneva',
};

const autoScope: AutoScope = {
  event: attachedEvent,
  viewport,
};

function wrapper({ children }: { children: ReactNode }): React.JSX.Element {
  return (
    <ChatConfigProvider config={{ baseUrl: 'http://api.test', apiVer: 'v1' }}>
      {children}
    </ChatConfigProvider>
  );
}

function createTransport(
  events: ChatStreamEvent[] = [
    { type: 'status', stage: 'accepted' },
    { type: 'token', text: 'Grounded answer [E1].' },
    { type: 'sources', sources: [eventSource] },
    done,
  ],
): { stream: ChatStreamFn; calls: StreamChatOptions[] } {
  const calls: StreamChatOptions[] = [];
  const stream: ChatStreamFn = (options) => {
    calls.push(options);
    for (const event of events) {
      options.onEvent(event);
    }
    return Promise.resolve();
  };
  return { stream, calls };
}

function resetStore(): void {
  useChatStore.setState({
    messages: [],
    threadId: createThreadId(),
    updatedAt: null,
    isOpen: false,
    isStreaming: false,
    activeId: null,
  });
  localStorage.clear();
}

beforeEach(resetStore);

describe('buildMapContext', () => {
  it('builds map context containing the attached event id and viewport bounds', () => {
    expect(buildMapContext(autoScope)).toEqual({
      event_id: attachedEvent.id,
      bbox: viewport,
    });
    expect(buildMapContext({ event: null, viewport })).toEqual({
      event_id: null,
      bbox: viewport,
    });
    expect(buildMapContext({ event: null, viewport: null })).toEqual({
      event_id: null,
      bbox: null,
    });
  });
});

describe('useChat', () => {
  it('sends the thread id and live map context, then applies the stream', async () => {
    const { stream, calls } = createTransport();
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream }),
      { wrapper },
    );
    const threadId = useChatStore.getState().threadId;

    act(() => {
      result.current.send('What changed?');
    });

    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe('http://api.test/api/v1/chat');
    expect(calls[0].payload).toEqual({
      message: 'What changed?',
      thread_id: threadId,
      context: { event_id: attachedEvent.id, bbox: viewport },
    });
    expect(result.current.messages[1]).toMatchObject({
      content: 'Grounded answer [E1].',
      status: 'complete',
      sources: [eventSource],
    });
  });

  it('reuses the same thread id across turns', async () => {
    const { stream, calls } = createTransport();
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream }),
      { wrapper },
    );

    act(() => {
      result.current.send('first question');
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    act(() => {
      result.current.send('second question');
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    expect(calls[1].payload.thread_id).toBe(calls[0].payload.thread_id);
    expect(calls[1].payload.thread_id).toBe(useChatStore.getState().threadId);
    expect(calls[1].payload.retry).toBeUndefined();
  });

  it('retries the last user message on the same thread', async () => {
    const { stream, calls } = createTransport();
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream }),
      { wrapper },
    );

    act(() => {
      result.current.send('question');
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    act(() => {
      result.current.retry();
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    expect(calls[1].payload.message).toBe('question');
    expect(calls[1].payload.thread_id).toBe(calls[0].payload.thread_id);
    expect(calls[1].payload.retry).toBe(true);
    expect(result.current.messages).toHaveLength(2);
    expect(result.current.messages[1].status).toBe('complete');
  });

  it('rehydrates persisted chat state on mount', async () => {
    const hydratedSpy = vi
      .spyOn(useChatStore.persist, 'hasHydrated')
      .mockReturnValue(false);
    const rehydrateSpy = vi
      .spyOn(useChatStore.persist, 'rehydrate')
      .mockResolvedValue(undefined);
    const { stream } = createTransport();

    renderHook(() => useChat({ autoScope, transport: stream }), { wrapper });

    await waitFor(() => expect(rehydrateSpy).toHaveBeenCalledTimes(1));

    hydratedSpy.mockRestore();
    rehydrateSpy.mockRestore();
  });

  it('aborts the active request when cancelled', async () => {
    let captured: StreamChatOptions | null = null;
    type Resolver = () => void;
    let resolveStream: Resolver = () => undefined;
    const stream: ChatStreamFn = (options) => {
      captured = options;
      return new Promise<void>((resolve) => {
        resolveStream = resolve;
      });
    };
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream }),
      {
        wrapper,
      },
    );

    act(() => {
      result.current.send('question');
    });
    await waitFor(() => expect(captured).not.toBeNull());

    act(() => {
      result.current.cancel();
    });

    const request = captured as StreamChatOptions | null;
    expect(request?.signal?.aborted).toBe(true);
    expect(result.current.isStreaming).toBe(false);
    expect(result.current.messages[1].status).toBe('cancelled');
    resolveStream();
  });

  it('aborts an active request and closes the panel', async () => {
    let captured: StreamChatOptions | null = null;
    const stream: ChatStreamFn = (options) => {
      captured = options;
      return new Promise<void>(() => undefined);
    };
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream }),
      {
        wrapper,
      },
    );

    act(() => {
      result.current.open();
      result.current.send('question');
    });
    await waitFor(() => expect(captured).not.toBeNull());

    act(() => {
      result.current.close();
    });

    const request = captured as StreamChatOptions | null;
    expect(request?.signal?.aborted).toBe(true);
    expect(result.current.isOpen).toBe(false);
    expect(result.current.messages[1].status).toBe('cancelled');
  });

  it('notifies source subscribers and clears them on close', async () => {
    const { stream } = createTransport();
    const onSources = vi.fn();
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream, onSources }),
      { wrapper },
    );

    act(() => {
      result.current.open();
      result.current.send('question');
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    expect(onSources).toHaveBeenCalledWith([eventSource]);
    onSources.mockClear();

    act(() => {
      result.current.close();
    });

    expect(onSources).toHaveBeenCalledWith([]);
  });

  it('opens web citations and forwards plotted citations', () => {
    const onCitationActivate = vi.fn();
    const openSpy = vi.spyOn(window, 'open').mockImplementation(() => null);
    const { stream } = createTransport();
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream, onCitationActivate }),
      { wrapper },
    );

    act(() => {
      result.current.activateCitation(webSource);
    });
    expect(openSpy).toHaveBeenCalledWith(
      'https://news.example.com/update',
      '_blank',
      'noopener,noreferrer',
    );

    act(() => {
      result.current.activateCitation(articleSource);
    });
    expect(openSpy).toHaveBeenCalledWith(
      'https://example.com/talks',
      '_blank',
      'noopener,noreferrer',
    );

    act(() => {
      result.current.activateCitation(eventSource);
    });
    expect(onCitationActivate).toHaveBeenCalledWith(eventSource);

    act(() => {
      result.current.activateCitation({
        ...eventSource,
        latitude: null,
        longitude: null,
      });
    });
    expect(onCitationActivate).toHaveBeenCalledTimes(1);

    openSpy.mockRestore();
  });

  it('maps transport failures to a retryable error message', async () => {
    const stream: ChatStreamFn = () =>
      Promise.reject(new Error('network down'));
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream }),
      {
        wrapper,
      },
    );

    act(() => {
      result.current.send('question');
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));

    expect(result.current.messages[1]).toMatchObject({
      status: 'error',
      error: {
        code: 'INTERNAL_ERROR',
        message: 'network down',
        retryable: true,
      },
    });
  });

  it('persists and clears the conversation', async () => {
    const { stream } = createTransport();
    const { result } = renderHook(
      () => useChat({ autoScope, transport: stream }),
      { wrapper },
    );

    act(() => {
      result.current.send('question');
    });
    await waitFor(() => expect(result.current.isStreaming).toBe(false));
    expect(result.current.messages).toHaveLength(2);
    expect(useChatStore.getState().updatedAt).toBeTypeOf('number');

    act(() => {
      result.current.clear();
    });
    expect(result.current.messages).toEqual([]);
    expect(useChatStore.getState().updatedAt).toBeNull();
  });
});
