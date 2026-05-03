'use client';

import { useState, useEffect } from 'react';
import { useRouter } from 'next/navigation';
import { Category, CategoryVariant, api } from '@/lib/api';
import ParameterRangeBar from './ParameterRangeBar';

// Use relative URLs - Next.js rewrites proxy /api/* to the Hono API server
const API_URL = '';

interface CategoryExpandedProps {
  category: Category;
  // When true, render inner content as a <div> instead of a table-row.
  // Used by the lg:hidden mobile cards path in CategoryLeaderboard.
  mobile?: boolean;
}

export default function CategoryExpanded({ category, mobile = false }: CategoryExpandedProps) {
  const router = useRouter();
  const [variants, setVariants] = useState<CategoryVariant[]>([]);
  const [loading, setLoading] = useState(true);
  const [showAll, setShowAll] = useState(false);
  const [error, setError] = useState<string | null>(null);
  
  useEffect(() => {
    setLoading(true);
    setError(null);
    api.categoryVariants(category.strategy_type_id, category.instrument_id, category.timeframe)
      .then(data => {
        setVariants(data.variants || []);
      })
      .catch(err => {
        console.error('Failed to load variants:', err);
        setError('Failed to load variants');
      })
      .finally(() => setLoading(false));
  }, [category.strategy_type_id, category.instrument_id, category.timeframe]);
  
  const displayedVariants = showAll ? variants : variants.slice(0, 5);
  const ranges = category.parameter_ranges || {};
  
  // Filter to only show parameter ranges that have actual values
  const validRanges = Object.entries(ranges).filter(
    ([, range]) => range.min !== null && range.max !== null
  );
  
  const inner = (
    <>
          {/* Parameter Ranges Section */}
          {validRanges.length > 0 && (
            <div className="bg-zinc-800/40 rounded-lg p-4 border border-zinc-700/50">
              <h4 className="text-sm font-semibold text-zinc-300 mb-4 flex items-center gap-2">
                <svg className="w-4 h-4 text-teal-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M12 6V4m0 2a2 2 0 100 4m0-4a2 2 0 110 4m-6 8a2 2 0 100-4m0 4a2 2 0 110-4m0 4v2m0-6V4m6 6v10m6-2a2 2 0 100-4m0 4a2 2 0 110-4m0 4v2m0-6V4" />
                </svg>
                Parameter Ranges
              </h4>
              <div className="space-y-3">
                {validRanges.map(([param, range]) => (
                  <ParameterRangeBar
                    key={param}
                    label={param}
                    min={Number(range.min)}
                    max={Number(range.max)}
                    avg={Number(range.avg) || Number(range.min)}
                    best={category.best_winner_params?.[param] as number | undefined}
                  />
                ))}
              </div>
            </div>
          )}
          
          {/* Variants List Section */}
          <div className="bg-zinc-800/40 rounded-lg p-4 border border-zinc-700/50">
            <h4 className="text-sm font-semibold text-zinc-300 mb-4 flex items-center gap-2">
              <svg className="w-4 h-4 text-teal-500" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M19 11H5m14 0a2 2 0 012 2v6a2 2 0 01-2 2H5a2 2 0 01-2-2v-6a2 2 0 012-2m14 0V9a2 2 0 00-2-2M5 11V9a2 2 0 012-2m0 0V5a2 2 0 012-2h6a2 2 0 012 2v2M7 7h10" />
              </svg>
              Variants ({category.variant_count})
            </h4>
            
            {loading ? (
              <div className="flex items-center gap-2 text-zinc-500 text-sm py-4">
                <div className="w-4 h-4 border-2 border-teal-500 border-t-transparent rounded-full animate-spin" />
                Loading variants...
              </div>
            ) : error ? (
              <div className="text-red-400 text-sm py-2">{error}</div>
            ) : variants.length === 0 ? (
              <div className="text-zinc-500 text-sm py-2">No variants found</div>
            ) : (
              <div className="space-y-1">
                {displayedVariants.map((v, idx) => (
                  <div
                    key={v.id}
                    className={`flex items-center justify-between py-2.5 px-3 rounded-md transition-colors ${
                      idx === 0 
                        ? 'bg-teal-900/30 border-l-2 border-teal-500' 
                        : 'hover:bg-zinc-700/40 border-l-2 border-transparent'
                    }`}
                  >
                    <div className="flex items-center gap-4 flex-1 min-w-0">
                      {idx === 0 && (
                        <span className="text-teal-400 text-sm" title="Best in category">★</span>
                      )}
                      <span className={`font-mono text-sm truncate ${idx === 0 ? 'text-zinc-200' : 'text-zinc-400'}`}>
                        {v.name || 'Unnamed'}
                      </span>
                      <span className={`font-bold tabular-nums ${idx === 0 ? 'text-teal-400' : 'text-teal-600'}`}>
                        {Number(v.apex_potential_score)?.toFixed(1) || '–'}
                      </span>
                      <span className="text-xs text-zinc-600 font-mono hidden md:block truncate max-w-[200px]">
                        {Object.entries(v.parameters || {})
                          .filter(([k]) => !['bar_size', 'timeframe', 'instrument'].includes(k))
                          .slice(0, 4)
                          .map(([k, val]) => `${k}:${val}`)
                          .join('  ')}
                      </span>
                    </div>
                    <button
                      onClick={(e) => {
                        e.stopPropagation();
                        router.push(`/explorer/${v.id}`);
                      }}
                      className="text-xs text-teal-500 hover:text-teal-400 px-2 py-1 rounded hover:bg-zinc-700/50 transition-colors"
                    >
                      View →
                    </button>
                  </div>
                ))}
                
                {variants.length > 5 && !showAll && (
                  <button
                    onClick={(e) => {
                      e.stopPropagation();
                      setShowAll(true);
                    }}
                    className="text-sm text-zinc-400 hover:text-zinc-300 mt-3 py-2 w-full text-center border border-zinc-700/50 rounded-md hover:bg-zinc-800/50 transition-colors"
                  >
                    Show all {variants.length} variants
                  </button>
                )}
              </div>
            )}
          </div>
          
          {/* Actions Bar */}
          <div className="flex gap-3 flex-wrap">
            <button
              onClick={(e) => {
                e.stopPropagation();
                router.push(`/explorer/${category.best_winner_id}`);
              }}
              className="flex items-center gap-2 px-4 py-2 bg-teal-600 hover:bg-teal-500 rounded-md text-sm text-white font-medium transition-colors"
            >
              <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 12a3 3 0 11-6 0 3 3 0 016 0z" />
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M2.458 12C3.732 7.943 7.523 5 12 5c4.478 0 8.268 2.943 9.542 7-1.274 4.057-5.064 7-9.542 7-4.477 0-8.268-2.943-9.542-7z" />
              </svg>
              View Best Strategy
            </button>
            <button
              onClick={(e) => {
                e.stopPropagation();
                window.open(`${API_URL}/api/export/ninjascript/${category.best_winner_id}`, '_blank');
              }}
              className="flex items-center gap-2 px-4 py-2 bg-zinc-700 hover:bg-zinc-600 rounded-md text-sm text-zinc-200 transition-colors"
            >
              <svg className="w-4 h-4" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M4 16v1a3 3 0 003 3h10a3 3 0 003-3v-1m-4-4l-4 4m0 0l-4-4m4 4V4" />
              </svg>
              Export NinjaScript
            </button>
          </div>
    </>
  );

  if (mobile) {
    return (
      <div className="bg-zinc-900/60 border-t border-ralph-border px-4 py-5">
        <div className="space-y-5">{inner}</div>
      </div>
    );
  }

  return (
    <tr className="bg-zinc-900/60">
      <td colSpan={7} className="px-4 py-5">
        <div className="space-y-5 ml-8">{inner}</div>
      </td>
    </tr>
  );
}
