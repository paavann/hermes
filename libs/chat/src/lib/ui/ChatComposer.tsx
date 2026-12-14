import { useEffect, useRef, useState } from 'react'

export interface ChatComposerProps {
  isStreaming: boolean;
  eventAttached: boolean;
  onSend: (message: string) => void;
  onCancel: () => void;
}

const MAX_MESSAGE_CHARS = 4000;

export function ChatComposer({
  isStreaming,
  eventAttached,
  onSend,
  onCancel,
}: ChatComposerProps): React.JSX.Element {
  const [value, setValue] = useState('');
  const textareaRef = useRef<HTMLTextAreaElement>(null);

  const canSend = !isStreaming && value.trim().length > 0;

  useEffect(() => {
    const el = textareaRef.current;
    if (el) {
      el.style.height = 'auto';
      const nextHeight = Math.min(Math.max(el.scrollHeight, 40), 120);
      el.style.height = `${nextHeight}px`;
    }
  }, [value]);

  useEffect(() => {
    const handleShortcut = (event: KeyboardEvent): void => {
      if (event.key !== '/' || event.metaKey || event.ctrlKey || event.altKey) {
        return;
      }
      const target = event.target as HTMLElement | null;
      if (
        target !== null &&
        (target.tagName === 'INPUT' ||
          target.tagName === 'TEXTAREA' ||
          target.isContentEditable)
      ) {
        return;
      }
      event.preventDefault();
      textareaRef.current?.focus();
    };

    window.addEventListener('keydown', handleShortcut);
    return () => window.removeEventListener('keydown', handleShortcut);
  }, []);

  const submit = (): void => {
    if (!canSend) {
      return;
    }
    onSend(value);
    setValue('');
  };

  return (
    <form
      className="flex shrink-0 flex-col gap-2 border-t border-border-subtle bg-black p-3 font-mono"
      onSubmit={(event) => {
        event.preventDefault();
        submit();
      }}
    >
      <textarea
        ref={textareaRef}
        value={value}
        onChange={(event) => setValue(event.target.value)}
        onKeyDown={(event) => {
          if (event.key === 'Enter' && !event.shiftKey) {
            event.preventDefault();
            submit();
          }
        }}
        maxLength={MAX_MESSAGE_CHARS}
        rows={1}
        disabled={isStreaming}
        placeholder={
          eventAttached
            ? 'ASK ABOUT THIS EVENT...'
            : 'ASK ABOUT THE VISIBLE MAP...'
        }
        aria-label="Chat message"
        className="custom-scrollbar w-full resize-none border border-border-subtle bg-black px-2.5 py-2 text-[11px] leading-relaxed text-ivory placeholder:text-slate-muted/35 transition-colors hover:border-border-bright focus:border-neon-blue focus:outline-none focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2 disabled:opacity-50"
      />

      <div className="flex items-center justify-between gap-2">
        <span className="text-[8px] uppercase tracking-[0.12em] text-slate-muted/35 tabular-nums">
          {value.length}/{MAX_MESSAGE_CHARS}
        </span>
        {isStreaming ? (
          <button
            type="button"
            onClick={onCancel}
            className="cursor-pointer border border-danger bg-danger px-3 py-1.5 text-[9px] font-bold uppercase tracking-[0.16em] text-black transition-colors hover:border-danger-bright hover:bg-danger-bright focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2"
          >
            STOP
          </button>
        ) : (
          <button
            type="submit"
            disabled={!canSend}
            className="cursor-pointer border border-neon-blue bg-neon-blue px-3 py-1.5 text-[9px] font-bold uppercase tracking-[0.16em] text-black transition-colors hover:border-neon-blue hover:bg-graphite hover:text-neon-blue focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2 disabled:cursor-default disabled:border-border-subtle disabled:bg-transparent disabled:text-slate-muted/30 disabled:hover:border-border-subtle disabled:hover:bg-transparent disabled:hover:text-slate-muted/30"
          >
            SEND
          </button>
        )}
      </div>
    </form>
  );
}
