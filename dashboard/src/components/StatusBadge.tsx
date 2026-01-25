'use client';

export type RefinementStatus = 'pending' | 'in_progress' | 'completed' | 'skipped' | 'discovered' | null | undefined;

interface StatusBadgeProps {
  status: RefinementStatus;
  improvement?: number;
  size?: 'sm' | 'md';
}

const STATUS_CONFIG: Record<
  NonNullable<RefinementStatus>,
  { label: string; className: string; icon: string }
> = {
  pending: {
    label: 'Pending',
    className: 'bg-yellow-900/30 text-yellow-400 border-yellow-700/50',
    icon: '⏳',
  },
  in_progress: {
    label: 'Refining',
    className: 'bg-blue-900/30 text-blue-400 border-blue-700/50',
    icon: '⚡',
  },
  completed: {
    label: 'Refined',
    className: 'bg-green-900/30 text-green-400 border-green-700/50',
    icon: '✓',
  },
  skipped: {
    label: 'Skipped',
    className: 'bg-gray-900/30 text-gray-400 border-gray-700/50',
    icon: '⊘',
  },
  discovered: {
    label: 'Discovered',
    className: 'bg-purple-900/30 text-purple-400 border-purple-700/50',
    icon: '🔍',
  },
};

export default function StatusBadge({ status, improvement, size = 'sm' }: StatusBadgeProps) {
  if (!status) return null;

  const config = STATUS_CONFIG[status as keyof typeof STATUS_CONFIG];
  if (!config) return null; // Fallback for unknown status values
  
  const sizeClasses = size === 'sm' ? 'text-xs px-2 py-0.5' : 'text-sm px-3 py-1';

  return (
    <span
      className={`inline-flex items-center gap-1 rounded-full border font-medium ${config.className} ${sizeClasses}`}
    >
      <span>{config.icon}</span>
      <span>{config.label}</span>
      {status === 'completed' && improvement !== undefined && improvement > 0 && (
        <span className="text-green-300">+{improvement.toFixed(1)}%</span>
      )}
    </span>
  );
}
