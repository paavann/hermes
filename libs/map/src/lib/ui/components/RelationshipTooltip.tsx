import type { EventRelationshipType } from '@hermes/util-types';

import { relationshipTypeColor } from '../relationship-theme';

export interface RelationshipHoverInfo {
  readonly kind: 'EDGE' | 'CORRIDOR';
  readonly type: EventRelationshipType;
  readonly confidence: number;
  readonly edgeCount: number;
  readonly label: string;
  readonly x: number;
  readonly y: number;
}

export interface RelationshipTooltipProps {
  readonly info: RelationshipHoverInfo;
}

export function RelationshipTooltip({
  info,
}: RelationshipTooltipProps): React.JSX.Element {
  const color = relationshipTypeColor(info.type);

  return (
    <div
      role="tooltip"
      className="pointer-events-none absolute z-30 max-w-[18rem] border border-border-bright bg-black px-2.5 py-2 font-mono"
      style={{
        left: info.x + 12,
        top: info.y + 12,
      }}
    >
      <div className="flex items-center gap-2 text-[9px] font-bold uppercase tracking-[0.14em]">
        <span
          className="h-1.5 w-1.5 shrink-0"
          style={{ backgroundColor: color }}
          aria-hidden="true"
        />
        <span style={{ color }}>{info.type}</span>
        <span className="tabular-nums text-slate-muted/50">
          {Math.round(info.confidence * 100)}%
        </span>
        {info.kind === 'CORRIDOR' ? (
          <span className="ml-auto tabular-nums text-signal-amber">
            {info.edgeCount} LINKS
          </span>
        ) : null}
      </div>
      <div className="mt-1 line-clamp-2 text-[9px] leading-relaxed text-bone/70">
        {info.label}
      </div>
      {info.kind === 'CORRIDOR' ? (
        <div className="mt-1 text-[8px] uppercase tracking-[0.14em] text-neon-blue/60">
          CLICK TO SPLIT CORRIDOR
        </div>
      ) : null}
    </div>
  );
}
