/**
 * Shared CORS options for the Ralph API.
 *
 * allowHeaders MUST stay nonempty. An empty/undefined list is the
 * GHSA-8j4g-w8fx-2239 ReDoS path (reflect + parse Access-Control-Request-Headers).
 */
export const allowedOrigins = [
  'https://ralph.rhds.dev',
  ...(process.env.NODE_ENV !== 'production' ? ['http://localhost:3000'] : []),
];

export const corsOptions = {
  origin: allowedOrigins,
  credentials: true,
  allowMethods: ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS'],
  allowHeaders: ['Content-Type', 'Authorization'],
};
