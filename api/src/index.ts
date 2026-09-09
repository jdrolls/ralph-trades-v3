/**
 * Ralph Trades V3 — Hono REST API
 *
 * Issue #30 refactor: handlers split into per-feature routers under `routes/`.
 * Auth is attached per-router (mutating routers carry the bearer-auth middleware
 * defined in `middleware/auth.ts`; read-only routers omit it).
 *
 * Routing strategy: each router keeps absolute URL paths (`/api/winners/...`)
 * and is mounted at `/`. Hono merges the routes; this preserves every URL
 * verbatim from the pre-split file so dashboard callers see no change.
 */

import { Hono } from 'hono';
import { cors } from 'hono/cors';
import { logger } from 'hono/logger';

import engineRouter from './routes/engine';
import winnersRouter from './routes/winners';
import leaderboardRouter from './routes/leaderboard';
import liveRouter from './routes/live';
import liveStrategyHistoryRouter from './routes/live-strategy-history';
import propFarmRouter from './routes/prop-farm';
import learningRouter from './routes/learning';
import riskRouter from './routes/risk';
import healthRouter from './routes/health';
import scalingRouter from './routes/scaling';
import homeRouter from './routes/home';
import forwardTestRouter from './routes/forward-test';
import evidenceVelocityCampaignRouter from './routes/evidence-velocity-campaign';

const app = new Hono();

const allowedOrigins = [
  'https://ralph.rhds.dev',
  ...(process.env.NODE_ENV !== 'production' ? ['http://localhost:3000'] : []),
];
app.use('*', cors({
  origin: allowedOrigins,
  credentials: true,
  allowMethods: ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
}));
app.use('*', logger());

// Mount feature routers. Order is informational — routes don't overlap.
app.route('/', healthRouter);
app.route('/', engineRouter);
app.route('/', winnersRouter);
app.route('/', leaderboardRouter);
app.route('/', liveRouter);
// #1703: slow historical payload for the strategy detail page — read-only router, no auth middleware.
app.route('/', liveStrategyHistoryRouter);
app.route('/', propFarmRouter);
app.route('/', learningRouter);
app.route('/', riskRouter);
app.route('/', scalingRouter);
app.route('/', homeRouter);
app.route('/', forwardTestRouter);
app.route('/', evidenceVelocityCampaignRouter);

const port = parseInt(process.env.PORT || '4000');

console.log(`Ralph API starting on 127.0.0.1:${port}`);
console.log(`DB URL set: ${!!process.env.DATABASE_URL}`);

export default {
  port,
  hostname: '127.0.0.1',
  fetch: app.fetch,
};
