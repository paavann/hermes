import { fireEvent, render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';

import type { ArticleResponse } from '@hermes/util-types';

import { ArticleSourceList } from './ArticleSourceList';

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

describe('ArticleSourceList', () => {
  it('collapses a syndicated family and expands its outlets', () => {
    render(
      <ArticleSourceList
        articles={[
          makeArticle('early', {
            title: 'Original report',
            family_id: 'fam-1',
            published_at: '2026-11-20T08:00:00Z',
          }),
          makeArticle('late', {
            title: 'Syndicated copy',
            family_id: 'fam-1',
            published_at: '2026-11-20T09:00:00Z',
          }),
        ]}
      />,
    );

    expect(screen.getByText('Original report')).toBeTruthy();
    expect(screen.queryByText('Syndicated copy')).toBeNull();

    fireEvent.click(screen.getByRole('button', { name: /\+1 outlet/i }));

    expect(screen.getByText('Syndicated copy')).toBeTruthy();
    expect(
      screen.getByRole('button', { name: /collapse outlets/i }),
    ).toBeTruthy();
  });

  it('renders every ungrouped article as its own source row', () => {
    render(
      <ArticleSourceList
        articles={[
          makeArticle('a', {
            title: 'First report',
            source_name: 'Reuters',
          }),
          makeArticle('b', {
            title: 'Second report',
            source_name: 'BBC News',
          }),
        ]}
      />,
    );

    expect(screen.getByText('First report')).toBeTruthy();
    expect(screen.getByText('Second report')).toBeTruthy();
    expect(screen.getByText('[reuters]')).toBeTruthy();
    expect(screen.getByText('[bbc]')).toBeTruthy();
  });
});
