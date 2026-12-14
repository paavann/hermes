import { Lightning } from '@phosphor-icons/react';
import { useEffect, useRef } from 'react';

import type { ChatSource } from '@hermes/util-types';

import type { ChatMessage } from '../store/chat-store';
import type { ChatEventContext } from '../types/chat-context.types';
import { MessageBubble } from './MessageBubble';

export interface MessageListProps {
  messages: readonly ChatMessage[];
  isStreaming: boolean;
  event: ChatEventContext | null;
  onRetry: () => void;
  onCitationActivate?: (source: ChatSource) => void;
  onSendPrompt?: (prompt: string) => void;
}

export function MessageList({
  messages,
  isStreaming,
  event,
  onRetry,
  onCitationActivate,
  onSendPrompt,
}: MessageListProps): React.JSX.Element {
  const endRef = useRef<HTMLDivElement>(null);
  const isEventAttached = event !== null;

  useEffect(() => {
    const node = endRef.current;
    if (node && typeof node.scrollIntoView === 'function') {
      node.scrollIntoView({ block: 'end' });
    }
  }, [messages, isStreaming]);

  if (messages.length === 0) {
    return (
      <div className="custom-scrollbar flex flex-1 flex-col gap-5 overflow-y-auto p-3.5">
        <div className="border border-border-subtle bg-onyx">
          <div className="flex items-center justify-between border-b border-border-subtle bg-black px-3 py-2 text-[9px] uppercase tracking-[0.18em]">
            <span className="font-bold text-neon-blue">BRIEFING</span>
          </div>

          <div className="space-y-4 p-4">
            <div>
              <p className="font-display text-lg font-medium leading-tight tracking-[-0.02em] text-ivory">
                {isEventAttached ? 'Event briefing' : 'Viewport briefing'}
              </p>
              <p className="mt-2 line-clamp-3 text-[10px] leading-relaxed text-slate-muted/70">
                {isEventAttached
                  ? 'Summarize this event, its actors, and its significance. Returns a focused briefing with the source evidence behind it.'
                  : 'Synthesize events, casualties, and critical developments across the visible map. Returns a prioritized situation briefing with key actors and source evidence.'}
              </p>
            </div>

            <button
              type="button"
              onClick={() =>
                onSendPrompt?.(
                  isEventAttached
                    ? 'Summarize this event and its significance.'
                    : 'Provide a concise situation briefing summarizing the visible events and key developments in this map view.',
                )
              }
              disabled={isStreaming}
              className="flex w-full cursor-pointer items-center justify-between gap-2 border border-neon-blue bg-neon-blue px-3 py-2.5 text-[10px] font-bold uppercase tracking-[0.16em] text-black transition-colors hover:bg-graphite hover:text-neon-blue focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2 disabled:cursor-default disabled:opacity-50"
            >
              <span className="flex items-center gap-2">
                <Lightning size={12} weight="bold" aria-hidden="true" />
                <span>
                  {isEventAttached ? 'SUMMARIZE THIS EVENT' : 'SUMMARIZE VIEWPORT'}
                </span>
              </span>
              <span aria-hidden="true">→</span>
            </button>
          </div>
        </div>

        <p className="mt-auto border-t border-border-subtle pt-3 text-[9px] leading-relaxed tracking-[0.04em] text-slate-muted/40">
          {isEventAttached
            ? 'Ask about this event or the visible map. Each answer cites the evidence behind its claims.'
            : 'Ask about the events in the current map view. Each answer cites the evidence behind its claims.'}
        </p>
      </div>
    );
  }

  return (
    <div className="custom-scrollbar flex flex-1 flex-col gap-5 overflow-y-auto px-3 py-4">
      {messages.map((message) => (
        <MessageBubble
          key={message.id}
          message={message}
          onRetry={onRetry}
          onCitationActivate={onCitationActivate}
        />
      ))}
      <div ref={endRef} />
    </div>
  );
}
