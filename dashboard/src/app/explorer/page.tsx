'use client';

import { useEffect, useState } from 'react';
import { api, Winner, WinnerIdentityMatch } from '@/lib/api';
import ExplorerIdentityMatches, { ExplorerSearchState, partitionExplorerResults } from '@/components/ExplorerIdentityMatches';
import ExplorerWinnerCard from '@/components/ExplorerWinnerCard';

export default function ExplorerPage() {
  const [winners, setWinners] = useState<Winner[]>([]);
  const [loading, setLoading] = useState(true);
  const [search, setSearch] = useState('');
  const [searchResponse, setSearchResponse] = useState<{
    query: string;
    matches: WinnerIdentityMatch[];
    truncated: boolean;
    error: boolean;
  } | null>(null);

  useEffect(() => {
    loadData();
  }, []);

  async function loadData() {
    setLoading(true);
    try {
      const data = await api.winners();
      setWinners(data);
    } catch (error) {
      console.error('Failed to load winners:', error);
    } finally {
      setLoading(false);
    }
  }

  const query = search.trim();

  useEffect(() => {
    if (!query) {
      setSearchResponse(null);
      return;
    }

    const controller = new AbortController();
    const timeout = window.setTimeout(async () => {
      try {
        const result = await api.winnerSearch(query, { signal: controller.signal });
        if (!controller.signal.aborted) {
          setSearchResponse({ query, matches: result.matches, truncated: result.truncated, error: false });
        }
      } catch (error) {
        if (!controller.signal.aborted) {
          console.error('Failed to search strategies:', error);
          setSearchResponse({ query, matches: [], truncated: false, error: true });
        }
      }
    }, 200);

    return () => {
      window.clearTimeout(timeout);
      controller.abort();
    };
  }, [query]);

  const searchPending = Boolean(query) && searchResponse?.query !== query;
  const currentMatches = searchResponse?.query === query ? searchResponse.matches : [];
  const searchFailed = searchResponse?.query === query && searchResponse.error;
  const searchTruncated = searchResponse?.query === query && searchResponse.truncated;
  const { eligible: eligibleSearchResults, excluded: excludedSearchResults } = partitionExplorerResults(currentMatches);
  const displayedWinners = query ? eligibleSearchResults : winners;

  if (loading) {
    return (
      <div className="flex items-center justify-center h-64">
        <div className="flex items-center gap-2 text-ralph-muted">
          <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
          Loading strategies...
        </div>
      </div>
    );
  }

  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-2xl font-bold text-ralph-text">Strategy Explorer</h1>
          <p className="text-ralph-muted mt-1">
            Deep dive into validated strategies
          </p>
        </div>
      </div>

      {/* Search */}
      <div className="flex gap-4">
        <div className="relative flex-1 max-w-md">
          <input
            type="text"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Search strategies..."
            className="w-full bg-ralph-bg border border-ralph-border rounded-lg px-4 py-2 pl-10 text-sm text-ralph-text placeholder-ralph-muted focus:outline-none focus:ring-1 focus:ring-ralph-accent"
          />
          <span className="absolute left-3 top-1/2 -translate-y-1/2 text-ralph-muted">
            🔍
          </span>
        </div>
        <div className="text-sm text-ralph-muted self-center">
          {query
            ? searchFailed
              ? 'Search unavailable'
              : `${currentMatches.length}${searchTruncated ? '+' : ''} matches`
            : `${winners.length} listed`}
        </div>
      </div>

      {/* Strategy Cards Grid */}
      <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
        {displayedWinners.map((winner) => (
          <ExplorerWinnerCard key={winner.id} winner={winner} />
        ))}
      </div>

      {query && searchTruncated && !searchFailed && (
        <p className="text-center text-sm text-ralph-muted">
          Showing the first 100 matches. Add more of the name, UUID, strategy, or instrument to narrow the search.
        </p>
      )}

      {excludedSearchResults.length > 0 && (
        <ExplorerIdentityMatches matches={excludedSearchResults} />
      )}

      <ExplorerSearchState
        query={query}
        pending={searchPending}
        failed={Boolean(searchFailed)}
        empty={currentMatches.length === 0}
      />
    </div>
  );
}
