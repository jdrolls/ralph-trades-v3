#!/usr/bin/env bun
/**
 * #1150 runtime privilege drift check.
 *
 * This checker is intentionally read-only: every query is a catalog lookup or
 * a has_*_privilege predicate. Use RALPH_PRIV_CHECK_PSQL to supply a complete
 * psql command prefix for CI or an ephemeral PostgreSQL instance.
 */

import { spawnSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { hostname } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const SCRIPT_DIR = dirname(fileURLToPath(import.meta.url));
const MANIFEST_PATH = join(SCRIPT_DIR, 'runtime_privilege_manifest.json');
const VERBOSE = process.argv.includes('--verbose');
const VALID_TABLE_PRIVILEGES = new Set([
  'SELECT',
  'INSERT',
  'UPDATE',
  'DELETE',
  'TRUNCATE',
  'REFERENCES',
  'TRIGGER',
]);
const IDENTIFIER = /^[a-z_][a-z0-9_]*$/;

interface ManifestEntry {
  table: string;
  privileges: string[];
}

interface Manifest {
  runtime_role: string;
  description: string;
  required_table_privileges: ManifestEntry[];
}

class ConfigurationError extends Error {}
class PsqlError extends Error {}

function sqlLiteral(value: string): string {
  return `'${value.replaceAll("'", "''")}'`;
}

function shellQuote(value: string): string {
  return `'${value.replaceAll("'", "'\"'\"'")}'`;
}

function loadManifest(): Manifest {
  let parsed: unknown;
  try {
    parsed = JSON.parse(readFileSync(MANIFEST_PATH, 'utf8'));
  } catch (error) {
    throw new ConfigurationError(
      `cannot read runtime privilege manifest at ${MANIFEST_PATH}: ${(error as Error).message}`,
    );
  }

  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new ConfigurationError('runtime privilege manifest must be a JSON object');
  }

  const candidate = parsed as Partial<Manifest>;
  if (typeof candidate.runtime_role !== 'string' || candidate.runtime_role.trim() === '') {
    throw new ConfigurationError('runtime privilege manifest runtime_role must be a non-empty string');
  }
  if (typeof candidate.description !== 'string') {
    throw new ConfigurationError('runtime privilege manifest description must be a string');
  }
  if (!Array.isArray(candidate.required_table_privileges) || candidate.required_table_privileges.length === 0) {
    throw new ConfigurationError('runtime privilege manifest must contain at least one table');
  }

  const seenTables = new Set<string>();
  const entries: ManifestEntry[] = [];
  for (const entry of candidate.required_table_privileges) {
    if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
      throw new ConfigurationError('each required_table_privileges entry must be an object');
    }
    const raw = entry as Partial<ManifestEntry>;
    if (typeof raw.table !== 'string' || !IDENTIFIER.test(raw.table)) {
      throw new ConfigurationError(`invalid manifest table name: ${String(raw.table)}`);
    }
    if (seenTables.has(raw.table)) {
      throw new ConfigurationError(`duplicate manifest table: ${raw.table}`);
    }
    seenTables.add(raw.table);

    if (!Array.isArray(raw.privileges) || raw.privileges.length === 0) {
      throw new ConfigurationError(`manifest table ${raw.table} must have at least one privilege`);
    }
    const privileges: string[] = [];
    const seenPrivileges = new Set<string>();
    for (const privilege of raw.privileges) {
      if (typeof privilege !== 'string' || !VALID_TABLE_PRIVILEGES.has(privilege)) {
        throw new ConfigurationError(`invalid table privilege for ${raw.table}: ${String(privilege)}`);
      }
      if (seenPrivileges.has(privilege)) {
        throw new ConfigurationError(`duplicate table privilege for ${raw.table}: ${privilege}`);
      }
      seenPrivileges.add(privilege);
      privileges.push(privilege);
    }
    entries.push({ table: raw.table, privileges });
  }

  return {
    runtime_role: candidate.runtime_role,
    description: candidate.description,
    required_table_privileges: entries,
  };
}

function psqlPrefix(): string {
  const override = process.env.RALPH_PRIV_CHECK_PSQL?.trim();
  if (override) return override;

  const localPsql = 'PGPASSWORD=ralph psql -h localhost -U ralph -d ralph';
  // Locality detection (gotcha #107, issues #1303/#1344). RALPH_DB_LOCAL=1 is the
  // authoritative signal, set by whichever systemd unit runs this on ralph-live —
  // the box hostname there is `vps-20eea485`, NOT `dora`, so a hostname-only gate
  // NEVER selects the local branch in production and the check ssh-to-selfs (`ssh
  // dora` does not resolve on the box) and dies with a CONNECTION ERROR. The
  // hostname test is retained only as a legacy fallback; it is never true on any
  // current box. Same contract as scripts/schema-snapshot-refresh.ts and
  // scripts/check_migrations_applied.sh.
  const dbIsLocal = process.env.RALPH_DB_LOCAL === '1' || hostname() === 'dora';
  return dbIsLocal ? localPsql : `ssh dora ${shellQuote(localPsql)}`;
}

function runScalar(sql: string): string {
  // Feed SQL over stdin (`-f -`) rather than as a `-c <sql>` argument. When the
  // psql prefix is `ssh dora '<psql>'`, appending `-c <shell-quoted-sql>` does
  // not survive the ssh boundary: ssh flattens its remote args and the SQL
  // reaches the remote shell unquoted (parens/quotes break it). stdin, by
  // contrast, is forwarded through ssh verbatim, so this works over the ssh hop
  // and for a direct local psql prefix alike.
  const command = `${psqlPrefix()} -tAqf -`;
  const result = spawnSync('bash', ['-c', command], { encoding: 'utf8', input: sql });
  if (result.error || result.status !== 0) {
    const detail = (result.stderr || result.error?.message || 'unknown psql failure').trim();
    throw new PsqlError(`psql query failed (status=${String(result.status)}): ${detail.slice(0, 500)}`);
  }
  return result.stdout.trim();
}

function requireBoolean(sql: string, context: string): boolean {
  const value = runScalar(sql);
  if (value !== 't' && value !== 'f') {
    throw new PsqlError(`psql returned unexpected ${context} result: ${JSON.stringify(value)}`);
  }
  return value === 't';
}

function listColumns(table: string): string[] {
  const rows = runScalar(
    `SELECT column_name FROM information_schema.columns WHERE table_schema='public' AND table_name=${sqlLiteral(table)} ORDER BY ordinal_position`,
  );
  return rows === '' ? [] : rows.split('\n');
}

function serialSequence(table: string, column: string): string | null {
  const sequence = runScalar(
    `SELECT pg_get_serial_sequence(${sqlLiteral(`public.${table}`)}, ${sqlLiteral(column)})`,
  );
  return sequence === '' ? null : sequence;
}

async function main(): Promise<number> {
  let manifest: Manifest;
  try {
    manifest = loadManifest();
  } catch (error) {
    console.error(`CONFIG ERROR: ${(error as Error).message}`);
    return 2;
  }

  const missing: string[] = [];
  let checked = 0;
  try {
    for (const entry of manifest.required_table_privileges) {
      const qualifiedTable = `public.${entry.table}`;
      const tableExists = requireBoolean(
        `SELECT to_regclass(${sqlLiteral(qualifiedTable)}) IS NOT NULL`,
        `table-exists result for ${qualifiedTable}`,
      );
      if (!tableExists) {
        missing.push(`MISSING table: ${entry.table} (does not exist)`);
        continue;
      }

      for (const privilege of entry.privileges) {
        checked += 1;
        const present = requireBoolean(
          `SELECT has_table_privilege(${sqlLiteral(manifest.runtime_role)}, ${sqlLiteral(qualifiedTable)}, ${sqlLiteral(privilege)})`,
          `table privilege result for ${entry.table}.${privilege}`,
        );
        if (!present) missing.push(`MISSING table privilege: ${entry.table}.${privilege}`);
      }

      if (!entry.privileges.includes('INSERT')) continue;
      for (const column of listColumns(entry.table)) {
        const sequence = serialSequence(entry.table, column);
        if (!sequence) continue;

        checked += 1;
        const present = requireBoolean(
          `SELECT has_sequence_privilege(${sqlLiteral(manifest.runtime_role)}, ${sqlLiteral(sequence)}, 'USAGE')`,
          `sequence privilege result for ${sequence}`,
        );
        if (!present) missing.push(`MISSING sequence privilege: ${sequence}.USAGE`);
      }
    }
  } catch (error) {
    const label = error instanceof PsqlError ? 'CONNECTION ERROR' : 'CHECK ERROR';
    console.error(`${label}: ${(error as Error).message}`);
    return 2;
  }

  if (missing.length > 0) {
    console.error(`runtime privilege drift detected for role ${manifest.runtime_role}:`);
    for (const item of missing) console.error(`  ${item}`);
    return 1;
  }

  console.log(`runtime privileges OK — ${checked} required privileges checked across ${manifest.required_table_privileges.length} tables`);
  if (VERBOSE) console.log(`manifest: ${MANIFEST_PATH}; role: ${manifest.runtime_role}`);
  return 0;
}

main()
  .then((code) => process.exit(code))
  .catch((error) => {
    console.error(`CHECK ERROR: ${(error as Error).stack ?? String(error)}`);
    process.exit(2);
  });
