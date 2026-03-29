'use client';

export default function StrategyError({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  return (
    <div className="p-8">
      <h2 className="text-xl text-red-400 mb-4">Strategy Page Error</h2>
      <pre className="bg-gray-900 p-4 rounded text-sm text-red-300 whitespace-pre-wrap mb-4">
        {error.message}
        {'\n\n'}
        {error.stack}
      </pre>
      <button onClick={reset} className="px-4 py-2 bg-ralph-accent text-white rounded">
        Try again
      </button>
    </div>
  );
}
