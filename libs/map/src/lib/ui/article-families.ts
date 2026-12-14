import type { ArticleResponse } from '@hermes/util-types';

export interface ArticleFamily {
  readonly key: string;
  readonly familyId: string | null;
  readonly representative: ArticleResponse;
  readonly others: ArticleResponse[];
}

export function articleDomain(url: string): string {
  try {
    return new URL(url).hostname.replace('www.', '');
  } catch {
    return 'source';
  }
}

export function articleOutletTag(article: ArticleResponse): string {
  const sourceName = article.source_name ?? '';
  const name = sourceName.toLowerCase();
  if (name.includes('reuters')) return 'reuters';
  if (name.includes('associated press') || name.includes('ap wire'))
    return 'ap';
  if (name.includes('france-presse') || name.includes('afp')) return 'afp';
  if (name.includes('united press') || name.includes('upi')) return 'upi';
  if (name.includes('bbc')) return 'bbc';
  if (name.includes('new york times') || name.includes('nyt')) return 'nyt';
  if (name.includes('washington post') || name.includes('wapo')) return 'wapo';
  if (name.includes('guardian')) return 'guardian';
  if (name.includes('politico')) return 'politico';
  if (name.includes('al jazeera')) return 'aljazeera';
  if (name.includes('deutsche welle') || name.includes('dw')) return 'dw';
  if (name.includes('nhk')) return 'nhk';
  if (name.includes('cbc')) return 'cbc';
  if (name.includes('cnn')) return 'cnn';
  if (name.includes('npr')) return 'npr';
  if (name.includes('wsj') || name.includes('wall street journal'))
    return 'wsj';
  if (name.includes('pbs')) return 'pbs';
  if (name.includes('euronews')) return 'euronews';

  const titleLower = article.title.toLowerCase();
  if (titleLower.endsWith('- reuters') || titleLower.endsWith(' - reuters')) {
    return 'reuters';
  }
  if (
    titleLower.endsWith('- the associated press') ||
    titleLower.endsWith('- ap news') ||
    titleLower.endsWith('- ap')
  ) {
    return 'ap';
  }
  if (
    titleLower.endsWith('- agence france-presse') ||
    titleLower.endsWith('- afp')
  ) {
    return 'afp';
  }
  if (titleLower.endsWith('- upi')) return 'upi';
  if (titleLower.endsWith('- bbc')) return 'bbc';

  const domain = articleDomain(article.url);
  if (domain.includes('reuters.com')) return 'reuters';
  if (domain.includes('apnews.com')) return 'ap';
  if (domain.includes('bbc.com') || domain.includes('bbc.co.uk')) return 'bbc';
  if (domain.includes('nytimes.com')) return 'nyt';
  if (domain.includes('washingtonpost.com')) return 'wapo';
  if (domain.includes('theguardian.com')) return 'guardian';

  if (sourceName.length > 0) {
    return sourceName
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/(^-|-$)/g, '');
  }

  return domain.split('.')[0] || 'source';
}

function publishedTimestamp(article: ArticleResponse): number {
  if (article.published_at === null) return Number.POSITIVE_INFINITY;
  const parsed = Date.parse(article.published_at);
  return Number.isNaN(parsed) ? Number.POSITIVE_INFINITY : parsed;
}

function compareArticles(
  left: ArticleResponse,
  right: ArticleResponse,
): number {
  const timeDelta = publishedTimestamp(left) - publishedTimestamp(right);
  if (timeDelta !== 0 && Number.isFinite(timeDelta)) return timeDelta;
  const sourceDelta = (left.source_name ?? '').localeCompare(
    right.source_name ?? '',
  );
  if (sourceDelta !== 0) return sourceDelta;
  return left.title.localeCompare(right.title);
}

function familyKey(article: ArticleResponse): string {
  return article.family_id ?? `article:${article.id}`;
}

/**
 * Collapse syndicated coverage into one row per article family. The earliest
 * member becomes the representative link; every other outlet stays reachable
 * through the family's outlet list.
 */
export function groupArticlesByFamily(
  articles: readonly ArticleResponse[],
): ArticleFamily[] {
  const families = new Map<string, ArticleResponse[]>();

  for (const article of articles) {
    const key = familyKey(article);
    const members = families.get(key);
    if (members === undefined) {
      families.set(key, [article]);
    } else {
      members.push(article);
    }
  }

  return Array.from(families.entries())
    .map(([key, members]) => {
      const sorted = [...members].sort(compareArticles);
      const [representative, ...others] = sorted;
      return {
        key,
        familyId: representative.family_id ?? null,
        representative,
        others,
      };
    })
    .sort((left, right) =>
      compareArticles(left.representative, right.representative),
    );
}
