'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { api, LiveOrderEntry, LivePosition } from '@/lib/api';
import {
  applyFailure,
  applySuccess,
  beginAttempt,
  initialPanel,
  withTimeout,
} from '@/lib/observation-panel';
import { PositionsMonitorView } from './PositionsMonitorView';

const POLL_MS = 5000;
const FETCH_TIMEOUT_MS = 8000;

export default function PositionMonitor() {
  const [positions, setPositions] = useState(() => initialPanel<LivePosition>());
  const [orders, setOrders] = useState(() => initialPanel<LiveOrderEntry>());
  const posEpoch = useRef(0);
  const ordEpoch = useRef(0);
  const posInFlight = useRef(false);
  const ordInFlight = useRef(false);

  const fetchData = useCallback(async () => {
    const now = Date.now();
    const reads: Promise<void>[] = [];

    if (!posInFlight.current) {
      posInFlight.current = true;
      const posId = ++posEpoch.current;
      setPositions((panel) => beginAttempt(panel, now));
      reads.push(
        withTimeout(api.livePositions(), FETCH_TIMEOUT_MS)
          .then((items) => {
            if (posId !== posEpoch.current) return;
            setPositions((panel) => applySuccess(panel, items, Date.now()));
          })
          .catch((error: unknown) => {
            if (posId !== posEpoch.current) return;
            const message = error instanceof Error ? error.message : 'Positions request failed';
            setPositions((panel) => applyFailure(panel, message, Date.now()));
          })
          .finally(() => {
            if (posId === posEpoch.current) posInFlight.current = false;
          }),
      );
    }

    if (!ordInFlight.current) {
      ordInFlight.current = true;
      const ordId = ++ordEpoch.current;
      setOrders((panel) => beginAttempt(panel, now));
      reads.push(
        withTimeout(api.liveOrders(50), FETCH_TIMEOUT_MS)
          .then((items) => {
            if (ordId !== ordEpoch.current) return;
            setOrders((panel) => applySuccess(panel, items, Date.now()));
          })
          .catch((error: unknown) => {
            if (ordId !== ordEpoch.current) return;
            const message = error instanceof Error ? error.message : 'Orders request failed';
            setOrders((panel) => applyFailure(panel, message, Date.now()));
          })
          .finally(() => {
            if (ordId === ordEpoch.current) ordInFlight.current = false;
          }),
      );
    }

    if (reads.length > 0) await Promise.allSettled(reads);
  }, []);

  useEffect(() => {
    fetchData();
    const interval = setInterval(fetchData, POLL_MS);
    return () => clearInterval(interval);
  }, [fetchData]);

  return <PositionsMonitorView positions={positions} orders={orders} />;
}
