export type PanelStatus = 'loading' | 'empty' | 'populated' | 'failed' | 'stale';

export type ObservationPanel<T> = {
  items: T[] | null;
  lastSuccessAt: number | null;
  lastAttemptAt: number | null;
  lastError: string | null;
  inFlight: boolean;
};

export function initialPanel<T>(): ObservationPanel<T> {
  return {
    items: null,
    lastSuccessAt: null,
    lastAttemptAt: null,
    lastError: null,
    inFlight: false,
  };
}

export function beginAttempt<T>(panel: ObservationPanel<T>, now: number): ObservationPanel<T> {
  return {
    ...panel,
    lastAttemptAt: now,
    inFlight: true,
  };
}

export function applySuccess<T>(
  panel: ObservationPanel<T>,
  items: T[],
  now: number,
): ObservationPanel<T> {
  return {
    items,
    lastSuccessAt: now,
    lastAttemptAt: panel.lastAttemptAt,
    lastError: null,
    inFlight: false,
  };
}

export function applyFailure<T>(
  panel: ObservationPanel<T>,
  error: string,
  now: number,
): ObservationPanel<T> {
  return {
    ...panel,
    lastError: error,
    lastAttemptAt: panel.lastAttemptAt ?? now,
    inFlight: false,
  };
}

export function classify<T>(panel: ObservationPanel<T>): PanelStatus {
  if (panel.items === null) {
    if (panel.inFlight || panel.lastAttemptAt === null) return 'loading';
    return 'failed';
  }
  if (panel.lastError !== null) return 'stale';
  return panel.items.length === 0 ? 'empty' : 'populated';
}

/** Map a TanStack Query observer snapshot onto #1699 ObservationPanel semantics. */
export function panelFromQuery<T>(
  query: {
    data: T[] | undefined;
    error: unknown;
    isFetching: boolean;
    dataUpdatedAt: number;
    errorUpdatedAt: number;
  },
  now: number = Date.now(),
): ObservationPanel<T> {
  const hasData = query.data !== undefined;
  const lastSuccessAt = hasData ? query.dataUpdatedAt : null;
  const lastAttemptAt = query.isFetching
    ? now
    : Math.max(query.dataUpdatedAt, query.errorUpdatedAt) || null;
  return {
    items: hasData ? query.data! : null,
    lastSuccessAt,
    lastAttemptAt,
    lastError: errorMessage(query.error),
    inFlight: query.isFetching,
  };
}

function errorMessage(error: unknown): string | null {
  if (error == null) return null;
  if (error instanceof Error && error.message) return error.message;
  return String(error);
}

export function withTimeout<T>(
  promise: Promise<T>,
  ms: number,
  errorMessage = 'timeout',
): Promise<T> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      reject(new Error(errorMessage));
    }, ms);
    promise.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        clearTimeout(timer);
        reject(error);
      },
    );
  });
}
