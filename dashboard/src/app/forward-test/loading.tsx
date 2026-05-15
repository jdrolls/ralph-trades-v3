/**
 * Suspense skeleton for /forward-test.
 *
 * Mirrors the page's two-tier layout (6 firm cards + bench table) with
 * pulsing placeholder blocks so the route doesn't pop in jankily.
 */
export default function Loading() {
  return (
    <div className="space-y-6 animate-pulse">
      {/* Header skeleton */}
      <div className="flex items-center justify-between gap-4 flex-wrap">
        <div>
          <div className="h-7 w-56 bg-ralph-card border border-ralph-border rounded" />
          <div className="h-4 w-80 bg-ralph-card border border-ralph-border rounded mt-2" />
        </div>
        <div className="h-3 w-40 bg-ralph-card border border-ralph-border rounded" />
      </div>

      {/* Firm cards skeleton (6 placeholders) */}
      <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-4">
        {Array.from({ length: 6 }).map((_, i) => (
          <div key={i} className="bg-ralph-card border border-ralph-border rounded-lg p-4 h-40">
            <div className="h-4 w-16 bg-ralph-border/50 rounded" />
            <div className="space-y-2 mt-4">
              <div className="h-3 w-full bg-ralph-border/30 rounded" />
              <div className="h-3 w-full bg-ralph-border/30 rounded" />
              <div className="h-3 w-2/3 bg-ralph-border/30 rounded" />
              <div className="h-3 w-2/3 bg-ralph-border/30 rounded" />
            </div>
          </div>
        ))}
      </div>

      {/* Bench rows skeleton */}
      <div className="space-y-3">
        <div className="flex items-center justify-between">
          <div className="h-5 w-32 bg-ralph-card border border-ralph-border rounded" />
          <div className="h-4 w-16 bg-ralph-card border border-ralph-border rounded" />
        </div>
        <div className="bg-ralph-card border border-ralph-border rounded-lg p-4 space-y-2">
          {Array.from({ length: 8 }).map((_, i) => (
            <div key={i} className="h-8 w-full bg-ralph-border/30 rounded" />
          ))}
        </div>
      </div>
    </div>
  );
}
