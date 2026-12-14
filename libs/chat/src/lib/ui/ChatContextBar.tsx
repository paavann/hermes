import { X } from '@phosphor-icons/react';

import type { ChatEventContext } from '../types/chat-context.types';

export interface ChatContextBarProps {
  event: ChatEventContext;
  onDetach?: () => void;
}

export function ChatContextBar({
  event,
  onDetach,
}: ChatContextBarProps): React.JSX.Element {
  return (
    <div
      data-testid="chat-context-bar"
      className="flex shrink-0 items-start justify-between gap-3 border-b border-l-2 border-border-subtle border-l-signal-amber bg-onyx px-3 py-2.5"
    >
      <div className="min-w-0">
        <div className="text-[8px] font-bold uppercase tracking-[0.18em] text-signal-amber">
          ATTACHED EVENT
        </div>
        <p className="mt-1 line-clamp-2 text-[10px] leading-snug text-ivory">
          {event.headline}
        </p>
        <p className="mt-1 truncate text-[8px] uppercase tracking-[0.12em] text-slate-muted/55">
          {[
            event.category.toUpperCase(),
            event.location ?? 'LOCATION UNKNOWN',
          ].join(' · ')}
        </p>
      </div>

      {onDetach !== undefined ? (
        <button
          type="button"
          onClick={onDetach}
          className="flex shrink-0 cursor-pointer items-center gap-1 border border-border-subtle bg-black px-1.5 py-1 text-[8px] font-bold uppercase tracking-[0.12em] text-slate-muted transition-colors hover:border-neon-blue hover:text-neon-blue focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2"
        >
          <X size={9} weight="bold" aria-hidden="true" />
          <span>DETACH</span>
        </button>
      ) : null}
    </div>
  );
}
