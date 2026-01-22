/**
 * Ralph Trades V3 - Database Connection
 */

import postgres from 'postgres';

const connectionString = process.env.DATABASE_URL || 
  'postgres://ralph:ralph@localhost:5432/ralph';

export const sql = postgres(connectionString, {
  max: 10,
  idle_timeout: 20,
  connect_timeout: 10,
});

export type SQL = typeof sql;
