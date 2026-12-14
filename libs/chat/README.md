# @hermes/chat

Conversational RAG client for Project Hermes. It holds the conversation in a
module-level Zustand store persisted to `localStorage`, parses the API's
Server-Sent Events stream, resolves the map scope for each turn, renders inline
citations, and exposes the HUD chat panel.

The library never talks to a model provider directly; it posts to
`POST /api/{apiVer}/chat` and consumes the stream. Server-side conversation
memory is owned by the API: it uses `AsyncPostgresSaver` over a health-checked
`psycopg_pool.AsyncConnectionPool` when reachable and falls back to process-local
`InMemorySaver` otherwise, so checkpoints reset if PostgreSQL checkpointing is
unavailable during a server restart (while the client retains its `localStorage`
transcript).

## Composition

`ChatPanel` owns the `useChat` hook and renders its own closed-state rail. Mount
it inside a positioned map container and provide the API configuration through
`ChatConfigProvider`.

```tsx
import { ChatConfigProvider, ChatPanel } from '@hermes/chat';
import type { AutoScope, ChatEventContext } from '@hermes/chat';
import type { BoundingBox, ChatSource } from '@hermes/util-types';

interface MapChatProps {
  attachedEvent: ChatEventContext | null;
  viewport: BoundingBox | null;
  onCitedEventsChange: (sources: ChatSource[]) => void;
  onCitationActivate: (source: ChatSource) => void;
  onDetachContext: () => void;
}

export function MapChat({
  attachedEvent,
  viewport,
  onCitedEventsChange,
  onCitationActivate,
  onDetachContext,
}: MapChatProps) {
  const autoScope: AutoScope = {
    event: attachedEvent,
    viewport,
  };

  return (
    <ChatConfigProvider
      config={{ baseUrl: import.meta.env.VITE_BASE_URL, apiVer: 'v1' }}
    >
      <ChatPanel
        autoScope={autoScope}
        onSources={onCitedEventsChange}
        onCitationActivate={onCitationActivate}
        onDetachContext={onDetachContext}
      />
    </ChatConfigProvider>
  );
}
```

`autoScope.event` is an explicitly attached event, not whichever popup is
currently open. The map popup's Explore action pins the event, closes the popup,
and opens the panel. The context bar appears only when an event is attached;
`DETACH` removes it and returns the chat to the implicit viewport scope.

The panel is an overlay, not a route. Closing it aborts an active stream, marks
the partial answer `cancelled`, clears citation highlights through `onSources`,
and preserves the conversation store for the next open. Citation activation is
owned by the app: `[W#]` and `[A#]` open their external URL in a new tab, `[T#]`
opens the event timeline drawer, and `[E#]` flies the map to the cited event.
`onCitationActivate` receives the resolved source for the app to focus.

## Scope contract

`useChat` attaches `context: { event_id, bbox }` from the pinned event and live viewport to every request. The backend infers the final scope during query planning: viewport by default whenever bounds are attached, event for questions that reference the attached event, and global only for explicit worldwide/out-of-view requests or when no map context is attached. The resolved scope is returned on every `done` event and rendered as a `VIEWPORT`, `EVENT`, or `GLOBAL` chip on the answer.

## Store

`useChatStore` is a module-level Zustand store persisted to `localStorage`
under the `hermes-chat` key:

- `messages`: `{ id, role, content, status, stage, sources, done, error }[]`
- `threadId`: server-side conversation key, sent as `thread_id`
- `updatedAt`: epoch millisecond timestamp used to expire idle conversations after 12 hours (`CHAT_PERSIST_TTL_MS`)
- `isOpen`, `isStreaming`, `activeId`
- `send`, `retry`, `cancel`, `clear`, `setOpen`, `toggleOpen`, `applyEvent`, `fail`

Only `threadId`, `updatedAt`, and `messages` are persisted. Stale `streaming` messages
rehydrate as `cancelled`, and threads older than `CHAT_PERSIST_TTL_MS` expire cleanly into a fresh `threadId`. `clear` empties the conversation and generates a new
`threadId`, so the server starts a fresh memory thread.

`stage` mirrors the latest `status` event (`accepted`, `planning`, `retrieving`,
`searching`, `generating`, `finalizing`). The bubble shows it as a waiting label
until the first token arrives; `done`, `error`, and `cancelled` clear it.

## Transport

`streamChat` posts JSON with native `fetch` and parses the response body with
`TextDecoder`. `parseSseStream` handles CRLF, comments, multi-line `data:`
fields, arbitrary chunk boundaries, unknown event types, and a trailing frame
without a blank line.

Non-2xx responses are parsed as the API error envelope (`err_code`, `err_msg`,
`details`). `ChatTransportErr` (`name = 'ChatTransportError'`) exposes `status`,
`code`, `retryAfter`, and `retryable`; `chatErrorFromTransport` maps unknown
codes to `INTERNAL_ERROR`. A stream that ends without `done` or `error` is
rejected as incomplete.

## Citations

`parseCitations(text, sources)` maps `[E#]`, `[A#]`, `[T#]`, and `[W#]` markers
to the `sources` event records by their registry `marker`, so out-of-order
citations (`[W2]` before `[W1]`) still resolve correctly. Sources without a
marker fall back to first-citation ordering. `[BG]` renders as background
knowledge. `resolveCitationSources(content, sources)` builds the message-wide
marker map so per-line rendering of a long answer keeps marker numbers aligned.

The API normalizes bare registered markers (`W1`, `e2`, `(W1, W2)`) into
bracketed citations before finalizing an answer, and the `done` event carries
the finalized `answer` so the client replaces streamed text with validated
markers.

## Testing

```bash
npx nx test @hermes/chat
```

The suite covers the store, SSE parser, hook scope resolution, citation
rendering, and the panel's open/close, streaming, retry, and keyboard behavior
with a mocked transport. No test reaches the network or a model provider.
