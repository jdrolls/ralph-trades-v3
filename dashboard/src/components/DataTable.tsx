'use client';

import { useState, useMemo, useEffect } from 'react';

export interface Column<T> {
  key: keyof T | string;
  label: string;
  sortable?: boolean;
  render?: (value: unknown, row: T) => React.ReactNode;
  width?: string;
  align?: 'left' | 'center' | 'right';
}

export interface PaginationState {
  total: number;
  page: number;
  pageSize: number;
}

interface DataTableProps<T extends { id: string }> {
  data: T[];
  columns: Column<T>[];
  pagination?: PaginationState;
  onPageChange?: (page: number) => void;
  onRowClick?: (row: T) => void;
  selectedRows?: string[];
  onSelectionChange?: (ids: string[]) => void;
  loading?: boolean;
  emptyMessage?: string;
  sortable?: boolean;
  defaultSort?: { key: string; order: 'asc' | 'desc' };
  onSort?: (key: string) => void; // Server-side sorting callback
}

function getNestedValue<T>(obj: T, path: string): unknown {
  return path.split('.').reduce((acc: unknown, part) => {
    if (acc && typeof acc === 'object' && part in acc) {
      return (acc as Record<string, unknown>)[part];
    }
    return undefined;
  }, obj);
}

export default function DataTable<T extends { id: string }>({
  data,
  columns,
  pagination,
  onPageChange,
  onRowClick,
  selectedRows = [],
  onSelectionChange,
  loading = false,
  emptyMessage = 'No data available',
  sortable = true,
  defaultSort,
  onSort,
}: DataTableProps<T>) {
  const [sortConfig, setSortConfig] = useState<{ key: string; order: 'asc' | 'desc' } | null>(
    defaultSort || null
  );

  // Update sortConfig when defaultSort changes (for server-side sorting)
  useEffect(() => {
    if (defaultSort) {
      setSortConfig(defaultSort);
    }
  }, [defaultSort?.key, defaultSort?.order]);

  // Only do client-side sorting if onSort is not provided
  const sortedData = useMemo(() => {
    if (!sortConfig || !sortable || onSort) return data;

    return [...data].sort((a, b) => {
      const aVal = getNestedValue(a, sortConfig.key);
      const bVal = getNestedValue(b, sortConfig.key);

      if (aVal === null || aVal === undefined) return 1;
      if (bVal === null || bVal === undefined) return -1;

      if (typeof aVal === 'number' && typeof bVal === 'number') {
        return sortConfig.order === 'asc' ? aVal - bVal : bVal - aVal;
      }

      const aStr = String(aVal).toLowerCase();
      const bStr = String(bVal).toLowerCase();
      return sortConfig.order === 'asc'
        ? aStr.localeCompare(bStr)
        : bStr.localeCompare(aStr);
    });
  }, [data, sortConfig, sortable, onSort]);

  const handleSort = (key: string) => {
    if (!sortable) return;

    // If onSort is provided, use server-side sorting
    if (onSort) {
      onSort(key);
      return;
    }

    // Otherwise, use client-side sorting
    setSortConfig((prev) => {
      if (prev?.key === key) {
        return { key, order: prev.order === 'asc' ? 'desc' : 'asc' };
      }
      return { key, order: 'desc' };
    });
  };

  const handleRowSelect = (id: string) => {
    if (!onSelectionChange) return;
    const newSelection = selectedRows.includes(id)
      ? selectedRows.filter((r) => r !== id)
      : [...selectedRows, id];
    onSelectionChange(newSelection);
  };

  const totalPages = pagination ? Math.ceil(pagination.total / pagination.pageSize) : 1;

  const allSelected = selectedRows.length === data.length && data.length > 0;

  return (
    <div className="bg-ralph-card border border-ralph-border rounded-lg overflow-hidden">
      {/* Desktop table — hidden below lg (1024px) */}
      <div className="hidden lg:block overflow-x-auto">
        <table className="w-full">
          <thead>
            <tr className="border-b border-ralph-border bg-ralph-bg">
              {onSelectionChange && (
                <th className="px-4 py-3 w-10">
                  <input
                    type="checkbox"
                    checked={allSelected}
                    onChange={() => {
                      if (selectedRows.length === data.length) {
                        onSelectionChange([]);
                      } else {
                        onSelectionChange(data.map((d) => d.id));
                      }
                    }}
                    className="rounded border-ralph-border bg-ralph-bg text-ralph-accent focus:ring-ralph-accent"
                  />
                </th>
              )}
              {columns.map((col) => (
                <th
                  key={String(col.key)}
                  className={`px-4 py-3 text-xs font-semibold uppercase tracking-wider text-ralph-muted ${
                    col.align === 'right' ? 'text-right' : col.align === 'center' ? 'text-center' : 'text-left'
                  } ${col.sortable !== false && sortable ? 'cursor-pointer hover:text-ralph-text select-none' : ''}`}
                  style={{ width: col.width }}
                  onClick={() => col.sortable !== false && handleSort(String(col.key))}
                >
                  <div className="flex items-center gap-1">
                    {col.label}
                    {sortConfig?.key === col.key && (
                      <span className="text-ralph-accent">
                        {sortConfig.order === 'asc' ? '↑' : '↓'}
                      </span>
                    )}
                  </div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {loading ? (
              <tr>
                <td
                  colSpan={columns.length + (onSelectionChange ? 1 : 0)}
                  className="px-4 py-12 text-center text-ralph-muted"
                >
                  <div className="flex items-center justify-center gap-2">
                    <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
                    Loading...
                  </div>
                </td>
              </tr>
            ) : sortedData.length === 0 ? (
              <tr>
                <td
                  colSpan={columns.length + (onSelectionChange ? 1 : 0)}
                  className="px-4 py-12 text-center text-ralph-muted"
                >
                  {emptyMessage}
                </td>
              </tr>
            ) : (
              sortedData.map((row) => (
                <tr
                  key={row.id}
                  className={`border-b border-ralph-border/50 transition-colors ${
                    onRowClick ? 'cursor-pointer hover:bg-ralph-bg' : ''
                  } ${selectedRows.includes(row.id) ? 'bg-ralph-accent/10' : ''}`}
                  onClick={() => onRowClick?.(row)}
                >
                  {onSelectionChange && (
                    <td className="px-4 py-3" onClick={(e) => e.stopPropagation()}>
                      <input
                        type="checkbox"
                        checked={selectedRows.includes(row.id)}
                        onChange={() => handleRowSelect(row.id)}
                        className="rounded border-ralph-border bg-ralph-bg text-ralph-accent focus:ring-ralph-accent"
                      />
                    </td>
                  )}
                  {columns.map((col) => {
                    const value = getNestedValue(row, String(col.key));
                    return (
                      <td
                        key={String(col.key)}
                        className={`px-4 py-3 text-sm ${
                          col.align === 'right' ? 'text-right' : col.align === 'center' ? 'text-center' : 'text-left'
                        }`}
                      >
                        {col.render ? col.render(value, row) : String(value ?? '-')}
                      </td>
                    );
                  })}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {/* Mobile card view — shown below lg. Sort is intentionally not surfaced
          on mobile (D3 in ISA): cards inherit the page's default sort. */}
      <div className="lg:hidden">
        {onSelectionChange && !loading && sortedData.length > 0 && (
          <div className="flex items-center gap-3 px-4 py-3 border-b border-ralph-border bg-ralph-bg">
            <input
              type="checkbox"
              checked={allSelected}
              onChange={() => {
                if (selectedRows.length === data.length) {
                  onSelectionChange([]);
                } else {
                  onSelectionChange(data.map((d) => d.id));
                }
              }}
              className="rounded border-ralph-border bg-ralph-bg text-ralph-accent focus:ring-ralph-accent"
            />
            <span className="text-xs uppercase tracking-wider text-ralph-muted">
              Select all ({selectedRows.length}/{data.length})
            </span>
          </div>
        )}

        {loading ? (
          <div className="px-4 py-12 text-center text-ralph-muted">
            <div className="flex items-center justify-center gap-2">
              <div className="w-4 h-4 border-2 border-ralph-accent border-t-transparent rounded-full animate-spin" />
              Loading...
            </div>
          </div>
        ) : sortedData.length === 0 ? (
          <div className="px-4 py-12 text-center text-ralph-muted">{emptyMessage}</div>
        ) : (
          <div className="divide-y divide-ralph-border">
            {sortedData.map((row) => {
              const isSelected = selectedRows.includes(row.id);
              return (
                <div
                  key={row.id}
                  onClick={() => onRowClick?.(row)}
                  className={`p-4 transition-colors ${
                    onRowClick ? 'cursor-pointer active:bg-ralph-bg' : ''
                  } ${isSelected ? 'bg-ralph-accent/10' : ''}`}
                >
                  {onSelectionChange && (
                    <div className="flex justify-end mb-2" onClick={(e) => e.stopPropagation()}>
                      <input
                        type="checkbox"
                        checked={isSelected}
                        onChange={() => handleRowSelect(row.id)}
                        className="rounded border-ralph-border bg-ralph-bg text-ralph-accent focus:ring-ralph-accent"
                      />
                    </div>
                  )}
                  <div className="space-y-2">
                    {columns.map((col) => {
                      const value = getNestedValue(row, String(col.key));
                      const valueAlignsRight = col.align === 'right' || col.align === 'center';
                      return (
                        <div
                          key={String(col.key)}
                          className="flex items-start justify-between gap-3"
                        >
                          <div className="text-xs uppercase tracking-wider text-ralph-muted shrink-0 pt-0.5">
                            {col.label}
                          </div>
                          <div
                            className={`text-sm min-w-0 break-words ${
                              valueAlignsRight ? 'text-right' : 'text-left'
                            }`}
                          >
                            {col.render ? col.render(value, row) : String(value ?? '-')}
                          </div>
                        </div>
                      );
                    })}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {pagination && totalPages > 1 && (
        <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-t border-ralph-border bg-ralph-bg">
          <div className="text-sm text-ralph-muted">
            Showing {(pagination.page - 1) * pagination.pageSize + 1} -{' '}
            {Math.min(pagination.page * pagination.pageSize, pagination.total)} of {pagination.total}
          </div>
          <div className="flex items-center gap-2">
            <button
              onClick={() => onPageChange?.(pagination.page - 1)}
              disabled={pagination.page <= 1}
              className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-card disabled:opacity-50 disabled:cursor-not-allowed"
            >
              Previous
            </button>
            <span className="text-sm text-ralph-muted">
              Page {pagination.page} of {totalPages}
            </span>
            <button
              onClick={() => onPageChange?.(pagination.page + 1)}
              disabled={pagination.page >= totalPages}
              className="px-3 py-1 text-sm border border-ralph-border rounded hover:bg-ralph-card disabled:opacity-50 disabled:cursor-not-allowed"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
