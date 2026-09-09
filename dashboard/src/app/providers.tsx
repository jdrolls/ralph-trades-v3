'use client';

import { QueryClientProvider } from '@tanstack/react-query';
import { useState } from 'react';
import { createDashboardQueryClient } from '@/lib/query-client';

export function Providers({ children }: { children: React.ReactNode }) {
  const [client] = useState(() => createDashboardQueryClient());
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
