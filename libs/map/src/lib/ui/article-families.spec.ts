import { describe, expect, it } from 'vitest';

import type { ArticleResponse } from '@hermes/util-types';

import {
  articleDomain,
  articleOutletTag,
  groupArticlesByFamily,
} from './article-families';

function makeArticle(
  id: string,
  overrides: Partial<ArticleResponse> = {},
): ArticleResponse {
  return {
    id,
    title: `Headline ${id}`,
    url: `https://example.com/${id}`,
    published_at: '2026-11-20T10:00:00Z',
    source_name: 'Example Wire',
    family_id: null,
    ...overrides,
  };
}

describe('groupArticlesByFamily', () => {
  it('collapses a family into one representative and keeps syndicated outlets', () => {
    const families = groupArticlesByFamily([
      makeArticle('late', {
        family_id: 'fam-1',
        source_name: 'Late Wire',
        published_at: '2026-11-20T12:00:00Z',
      }),
      makeArticle('early', {
        family_id: 'fam-1',
        source_name: 'Early Wire',
        published_at: '2026-11-20T08:00:00Z',
      }),
      makeArticle('solo', { family_id: null }),
    ]);

    expect(families).toHaveLength(2);
    const syndicated = families.find((family) => family.familyId === 'fam-1');
    expect(syndicated?.representative.id).toBe('early');
    expect(syndicated?.others.map((article) => article.id)).toEqual(['late']);

    const solo = families.find((family) => family.familyId === null);
    expect(solo?.key).toBe('article:solo');
    expect(solo?.others).toHaveLength(0);
  });
});

describe('articleOutletTag', () => {
  it('prefers known outlet names', () => {
    expect(articleOutletTag(makeArticle('a', { source_name: 'Reuters' }))).toBe(
      'reuters',
    );
    expect(
      articleOutletTag(
        makeArticle('b', {
          source_name: 'Associated Press',
        }),
      ),
    ).toBe('ap');
  });

  it('falls back to the normalized domain', () => {
    expect(
      articleOutletTag(
        makeArticle('c', {
          source_name: null,
          url: 'https://www.example-news.co.uk/story',
        }),
      ),
    ).toBe('example-news');
    expect(articleDomain('not a url')).toBe('source');
  });
});
