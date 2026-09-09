export const POLL_POSITIONS_MS = 5_000; // current positions, live status, live strategy detail
export const POLL_ACCOUNT_MS = 30_000; // engine heartbeat, home today, prop-farm
export const POLL_RESEARCH_MS = 30_000; // discovery stats/activity/score distribution (was 5s)
export const POLL_HEALTH_MS = 60_000;
export const FETCH_TIMEOUT_MS = 8_000; // positions/orders timeout from #1699

/** Combine a query abort signal with an 8s (or caller) timeout so hung reads cancel. */
export function combineTimeoutSignal(
  signal: AbortSignal | undefined,
  timeoutMs: number,
): AbortSignal {
  const timeoutSignal =
    typeof AbortSignal.timeout === 'function'
      ? AbortSignal.timeout(timeoutMs)
      : createTimeoutSignal(timeoutMs);

  if (!signal) return timeoutSignal;
  if (typeof AbortSignal.any === 'function') {
    return AbortSignal.any([signal, timeoutSignal]);
  }

  const controller = new AbortController();
  const abort = () => {
    if (!controller.signal.aborted) controller.abort();
  };
  if (signal.aborted || timeoutSignal.aborted) {
    abort();
    return controller.signal;
  }
  signal.addEventListener('abort', abort, { once: true });
  timeoutSignal.addEventListener('abort', abort, { once: true });
  return controller.signal;
}

function createTimeoutSignal(timeoutMs: number): AbortSignal {
  const controller = new AbortController();
  setTimeout(() => controller.abort(), timeoutMs);
  return controller.signal;
}
