/**
 * Ralph Trades V3 - Database Connection
 */

import postgres from 'postgres';

const connectionString = process.env.DATABASE_URL || 'postgres://ralph:ralph@127.0.0.1:5432/ralph';

export const sql = postgres(connectionString, {
  max: 5,
  idle_timeout: 10,
  connect_timeout: 10,
  types: {},
  connection: {
    statement_timeout: '10000',
  },
});

export type SQL = typeof sql;
