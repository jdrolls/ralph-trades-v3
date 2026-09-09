'use client';

import { useQuery } from '@tanstack/react-query';
import { api, LiveOrderEntry, LivePosition } from '@/lib/api';
import { panelFromQuery } from '@/lib/observation-panel';
import { FETCH_TIMEOUT_MS, POLL_POSITIONS_MS, combineTimeoutSignal } from '@/lib/poll-policy';
import { queryKeys } from '@/lib/query-keys';
import { PositionsMonitorView } from './PositionsMonitorView';

export default function PositionMonitor() {
  const positionsQuery = useQuery({
    queryKey: queryKeys.livePositions,
    queryFn: ({ signal }) =>
      api.livePositions({ signal: combineTimeoutSignal(signal, FETCH_TIMEOUT_MS) }),
    refetchInterval: POLL_POSITIONS_MS,
    refetchIntervalInBackground: false,
  });

  const ordersQuery = useQuery({
    queryKey: queryKeys.liveOrders(50),
    queryFn: ({ signal }) =>
      api.liveOrders(50, undefined, { signal: combineTimeoutSignal(signal, FETCH_TIMEOUT_MS) }),
    refetchInterval: POLL_POSITIONS_MS,
    refetchIntervalInBackground: false,
  });

  const positions = panelFromQuery<LivePosition>({
    data: positionsQuery.data,
    error: positionsQuery.error,
    isFetching: positionsQuery.isFetching,
    dataUpdatedAt: positionsQuery.dataUpdatedAt,
    errorUpdatedAt: positionsQuery.errorUpdatedAt,
  });

  const orders = panelFromQuery<LiveOrderEntry>({
    data: ordersQuery.data,
    error: ordersQuery.error,
    isFetching: ordersQuery.isFetching,
    dataUpdatedAt: ordersQuery.dataUpdatedAt,
    errorUpdatedAt: ordersQuery.errorUpdatedAt,
  });

  return <PositionsMonitorView positions={positions} orders={orders} />;
}
