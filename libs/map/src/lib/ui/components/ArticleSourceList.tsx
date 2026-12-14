import { useState } from 'react';
import { ArrowSquareOut, CaretDown, CaretRight } from '@phosphor-icons/react';

import type { ArticleResponse } from '@hermes/util-types';

import {
  articleDomain,
  articleOutletTag,
  groupArticlesByFamily,
} from '../article-families';

export interface ArticleSourceListProps {
  readonly articles: readonly ArticleResponse[];
}

interface ArticleLinkProps {
  readonly article: ArticleResponse;
  readonly index?: number;
  readonly compact?: boolean;
}

function ArticleLink({
  article,
  index,
  compact = false,
}: ArticleLinkProps): React.JSX.Element {
  const domain = articleDomain(article.url);
  const outlet = articleOutletTag(article);

  return (
    <a
      href={article.url}
      target="_blank"
      rel="noopener noreferrer"
      className="group flex items-start gap-2.5 py-2.5 transition-colors hover:bg-graphite focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-2"
    >
      {index !== undefined ? (
        <span className="shrink-0 tabular-nums text-[9px] text-slate-muted/30">
          {String(index).padStart(2, '0')}
        </span>
      ) : null}
      <span className="min-w-0 flex-1">
        <span
          className={
            compact
              ? 'line-clamp-2 block text-[10px] leading-relaxed text-bone/70 group-hover:text-ivory'
              : 'block truncate text-[10px] leading-relaxed text-bone/75 group-hover:text-ivory'
          }
        >
          {article.title}
        </span>
        <span className="mt-0.5 block text-[9px] uppercase tracking-[0.12em] text-slate-muted/45">
          <span className="text-neon-blue/80">[{outlet}]</span> {domain}
        </span>
      </span>
      <ArrowSquareOut
        size={11}
        weight="bold"
        aria-hidden="true"
        className="mt-0.5 shrink-0 text-slate-muted/30 transition-colors group-hover:text-neon-blue"
      />
    </a>
  );
}

/**
 * Coverage list collapsed by syndication family: one representative link per
 * story family with every additional outlet available behind an expander.
 */
export function ArticleSourceList({
  articles,
}: ArticleSourceListProps): React.JSX.Element {
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set());
  const families = groupArticlesByFamily(articles);

  const toggleFamily = (key: string): void => {
    setExpanded((previous) => {
      const next = new Set(previous);
      if (next.has(key)) {
        next.delete(key);
      } else {
        next.add(key);
      }
      return next;
    });
  };

  return (
    <ul className="border-t border-border-subtle">
      {families.map((family, index) => {
        const isExpanded = expanded.has(family.key);
        return (
          <li key={family.key} className="border-b border-border-subtle/60">
            <ArticleLink article={family.representative} index={index + 1} />
            {family.others.length > 0 ? (
              <>
                <button
                  type="button"
                  onClick={() => toggleFamily(family.key)}
                  aria-expanded={isExpanded}
                  className="flex w-full cursor-pointer items-center gap-1.5 border-t border-border-subtle/40 px-1 py-1.5 text-left text-[9px] font-bold uppercase tracking-[0.14em] text-slate-muted/55 transition-colors hover:bg-graphite hover:text-neon-blue focus-visible:outline-1 focus-visible:outline-neon-blue focus-visible:outline-offset-[-1px]"
                >
                  {isExpanded ? (
                    <CaretDown size={10} weight="bold" aria-hidden="true" />
                  ) : (
                    <CaretRight size={10} weight="bold" aria-hidden="true" />
                  )}
                  <span>
                    {isExpanded
                      ? 'COLLAPSE OUTLETS'
                      : `+${family.others.length} ${
                          family.others.length === 1 ? 'OUTLET' : 'OUTLETS'
                        }`}
                  </span>
                </button>
                {isExpanded ? (
                  <ul className="border-l border-border-subtle/60 pl-3">
                    {family.others.map((article) => (
                      <li
                        key={article.id}
                        className="border-t border-border-subtle/30"
                      >
                        <ArticleLink article={article} compact />
                      </li>
                    ))}
                  </ul>
                ) : null}
              </>
            ) : null}
          </li>
        );
      })}
    </ul>
  );
}
