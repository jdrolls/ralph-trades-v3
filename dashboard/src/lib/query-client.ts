import { QueryClient } from '@tanstack/react-query';

export function createDashboardQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: {
        retry: false, // do not add retries that did not exist
        refetchOnWindowFocus: true, // prompt foreground refresh
        refetchOnReconnect: true,
        refetchIntervalInBackground: false, // visibility-aware: pause in background
        staleTime: 0,
      },
      mutations: {
        // Load-bearing for #1700: never blind-retry order/enable/disable mutations.
        retry: false,
      },
    },
  });
}
