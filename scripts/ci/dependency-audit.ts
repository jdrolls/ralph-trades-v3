#!/usr/bin/env bun
/**
 * Dependency audit enforcement (#1708).
 *
 * bun scripts/ci/dependency-audit.ts bun --json <file>
 * bun scripts/ci/dependency-audit.ts pip --json <file>
 * bun scripts/ci/dependency-audit.ts bun --cwd api
 * bun scripts/ci/dependency-audit.ts exceptions-validate
 *
 * Threshold: high (critical+high fail; moderate/low reported, do not fail).
 * pip-audit JSON often omits severity — missing severity is treated as high,
 * so the engine gate is fail-closed on any finding unless excepted.
 * Fail closed on unparseable audit JSON. Expired exceptions never suppress.
 */
import { existsSync, readFileSync } from 'node:fs';
import { dirname, join, resolve } from 'node:path';

export type AuditFinding = {
  package: string;
  id: string;
  severity: string;
  aliases?: string[];
};

export type AuditException = {
  ecosystem: string;
  package: string;
  ids: string[];
  reason: string;
  expires: string;
};

export type ExceptionsFile = {
  version: number;
  exceptions: AuditException[];
};

export type EvaluateResult = {
  ok: boolean;
  unapproved: AuditFinding[];
  excepted: AuditFinding[];
  reported: AuditFinding[];
  errors: string[];
};

const ADVISORY_RE = /GHSA-[a-z0-9]+-[a-z0-9]+-[a-z0-9]+|CVE-\d{4}-\d+|PYSEC-\d{4}-\d+|OSV-[A-Z0-9-]+/gi;
const DATE_RE = /^\d{4}-\d{2}-\d{2}$/;
const FAIL_SEVERITIES = new Set(['high', 'critical']);

export function utcToday(now: Date = new Date()): string {
  return now.toISOString().slice(0, 10);
}

function asRecord(value: unknown): Record<string, unknown> | null {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : null;
}

function str(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value);
}

function namedAdvisory(id: string): boolean {
  return /^(GHSA-|CVE-|PYSEC-|OSV-)/i.test(id);
}

export function extractAdvisoryIds(...values: unknown[]): string[] {
  const named: string[] = [];
  const other: string[] = [];
  const seen = new Set<string>();
  const add = (id: string) => {
    const n = namedAdvisory(id) ? normalizeGhsa(id) : id;
    if (!n || seen.has(n)) return;
    seen.add(n);
    (namedAdvisory(n) ? named : other).push(n);
  };
  for (const value of values) {
    if (Array.isArray(value)) {
      for (const item of value) extractAdvisoryIds(item).forEach(add);
      continue;
    }
    const text = str(value);
    if (!text) continue;
    const matches = text.match(ADVISORY_RE);
    if (matches) {
      for (const m of matches) add(m);
    } else if (/^\d+$/.test(text)) {
      add(text);
    } else if (text.length >= 8 && text.length < 80 && !text.includes(' ')) {
      add(text);
    }
  }
  return [...named, ...other];
}

function normalizeGhsa(id: string): string {
  const m = id.match(/GHSA-[a-z0-9]+-[a-z0-9]+-[a-z0-9]+/i);
  if (m) {
    const parts = m[0].split('-');
    return `GHSA-${parts[1]}-${parts[2]}-${parts[3]}`;
  }
  return id;
}

function findingIds(finding: AuditFinding): Set<string> {
  const ids = new Set<string>();
  for (const raw of [finding.id, ...(finding.aliases ?? [])]) {
    const n = normalizeGhsa(raw);
    ids.add(n);
    ids.add(n.toLowerCase());
    ids.add(raw);
    ids.add(raw.toLowerCase());
  }
  return ids;
}

function packageName(raw: unknown, fallback = ''): string {
  if (typeof raw === 'string') return raw;
  const rec = asRecord(raw);
  if (!rec) return fallback;
  return str(rec.name || rec.package || rec.module_name || rec.moduleName || fallback);
}

function severityOf(raw: unknown, fallback: string): string {
  const rec = asRecord(raw);
  const s = str(rec?.severity ?? rec?.Severity ?? fallback).toLowerCase();
  return s || fallback;
}

function pushFinding(
  out: AuditFinding[],
  pkg: string,
  id: string,
  severity: string,
  aliases: string[] = [],
): void {
  if (!pkg || !id) return;
  const primary = normalizeGhsa(id);
  const extra = aliases.filter((a) => a && a !== primary);
  out.push({
    package: pkg,
    id: primary,
    severity: (severity || 'high').toLowerCase(),
    ...(extra.length ? { aliases: extra } : {}),
  });
}

function parseAlertsArray(items: unknown[], pkgHint = ''): AuditFinding[] {
  const out: AuditFinding[] = [];
  for (const item of items) {
    const rec = asRecord(item);
    if (!rec) continue;
    const pkg = packageName(rec, pkgHint) || str(rec.name);
    const ids = extractAdvisoryIds(rec.id, rec.advisory, rec.ghsa, rec.url, rec.identifiers, rec.aliases);
    const aliases = extractAdvisoryIds(rec.aliases, rec.identifiers);
    const severity = severityOf(rec, 'high');
    if (ids.length === 0) continue;
    pushFinding(out, pkg, ids[0], severity, [...new Set([...ids.slice(1), ...aliases])]);
  }
  return out;
}

export function parseBunAuditJson(input: unknown): AuditFinding[] {
  if (typeof input === 'string') {
    return parseBunAuditJson(JSON.parse(extractJsonText(input)));
  }
  if (Array.isArray(input)) return parseAlertsArray(input);

  const root = asRecord(input);
  if (!root) return [];

  if (Array.isArray(root.alerts)) return parseAlertsArray(root.alerts);
  if (Array.isArray(root.advisories)) return parseAlertsArray(root.advisories);

  const advisories = asRecord(root.advisories);
  if (advisories) {
    const out: AuditFinding[] = [];
    for (const [key, value] of Object.entries(advisories)) {
      const rec = asRecord(value);
      if (!rec) continue;
      const pkgFromPackages = Array.isArray(rec.packages)
        ? packageName(rec.packages[0], '')
        : '';
      const pkg = packageName(rec, pkgFromPackages || str(rec.module_name));
      const ids = extractAdvisoryIds(key, rec.id, rec.url, rec.github_advisory_id, rec.cves);
      const severity = severityOf(rec, 'high');
      if (ids.length === 0) continue;
      pushFinding(out, pkg || 'unknown', ids[0], severity, ids.slice(1));
    }
    return out;
  }

  const out: AuditFinding[] = [];
  for (const [pkg, value] of Object.entries(root)) {
    if (pkg === 'meta' || pkg === 'metadata') continue;
    if (!Array.isArray(value)) continue;
    out.push(...parseAlertsArray(value, pkg));
  }
  return out;
}

export function parsePipAuditJson(input: unknown): AuditFinding[] {
  if (typeof input === 'string') {
    return parsePipAuditJson(JSON.parse(extractJsonText(input)));
  }
  const root = asRecord(input);
  const deps = Array.isArray(input)
    ? input
    : Array.isArray(root?.dependencies)
      ? root!.dependencies
      : [];
  const out: AuditFinding[] = [];
  for (const dep of deps) {
    const rec = asRecord(dep);
    if (!rec) continue;
    const pkg = packageName(rec);
    const vulns = Array.isArray(rec.vulns) ? rec.vulns : [];
    for (const vuln of vulns) {
      const v = asRecord(vuln) ?? {};
      const ids = extractAdvisoryIds(v.id, v.aliases);
      const severity = str(v.severity).toLowerCase() || 'high';
      if (ids.length === 0) continue;
      pushFinding(out, pkg, ids[0], severity, ids.slice(1));
    }
  }
  return out;
}

export function extractJsonText(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) throw new Error('empty audit JSON');
  if (trimmed.startsWith('{') || trimmed.startsWith('[')) return trimmed;
  const obj = trimmed.indexOf('{');
  const arr = trimmed.indexOf('[');
  const start = [obj, arr].filter((i) => i >= 0).sort((a, b) => a - b)[0];
  if (start == null) throw new Error('malformed audit JSON: no JSON object/array');
  return trimmed.slice(start);
}

export function parseAuditJson(kind: 'bun' | 'pip', raw: string): AuditFinding[] {
  let parsed: unknown;
  try {
    parsed = JSON.parse(extractJsonText(raw));
  } catch (err) {
    throw new Error(`malformed audit JSON (fail closed): ${err instanceof Error ? err.message : String(err)}`);
  }
  return kind === 'pip' ? parsePipAuditJson(parsed) : parseBunAuditJson(parsed);
}

function isExpired(expires: string, nowUtc: string): boolean {
  return expires <= nowUtc;
}

export function validateExceptionsFile(
  file: unknown,
  nowUtc: string = utcToday(),
): { ok: boolean; exceptions: AuditException[]; errors: string[] } {
  const errors: string[] = [];
  const rec = asRecord(file);
  if (!rec) return { ok: false, exceptions: [], errors: ['exceptions file is not an object'] };
  if (rec.version !== 1) errors.push(`exceptions version must be 1, got ${String(rec.version)}`);
  if (!Array.isArray(rec.exceptions)) {
    return { ok: false, exceptions: [], errors: [...errors, 'exceptions must be an array'] };
  }
  const exceptions: AuditException[] = [];
  rec.exceptions.forEach((item, i) => {
    const e = asRecord(item);
    if (!e) {
      errors.push(`exception[${i}] is not an object`);
      return;
    }
    const ecosystem = str(e.ecosystem);
    const pkg = str(e.package);
    const reason = str(e.reason);
    const expires = str(e.expires);
    const ids = Array.isArray(e.ids) ? e.ids.map(str).filter(Boolean) : [];
    if (!ecosystem) errors.push(`exception[${i}] missing ecosystem`);
    if (!pkg) errors.push(`exception[${i}] missing package`);
    if (ids.length === 0) errors.push(`exception[${i}] ids must be a nonempty array`);
    if (reason.length < 20) errors.push(`exception[${i}] reason must be >= 20 chars`);
    if (!DATE_RE.test(expires)) errors.push(`exception[${i}] expires must be YYYY-MM-DD`);
    else if (isExpired(expires, nowUtc)) {
      errors.push(`exception[${i}] ${ecosystem}/${pkg} expired on ${expires} (today ${nowUtc})`);
    }
    exceptions.push({ ecosystem, package: pkg, ids, reason, expires });
  });
  return { ok: errors.length === 0, exceptions, errors };
}

function exceptionMatches(
  finding: AuditFinding,
  exception: AuditException,
  ecosystem: string,
  nowUtc: string,
): boolean {
  if (exception.ecosystem !== ecosystem) return false;
  if (exception.package !== finding.package) return false;
  if (isExpired(exception.expires, nowUtc)) return false;
  const ids = findingIds(finding);
  return exception.ids.some((id) => ids.has(id) || ids.has(normalizeGhsa(id)) || ids.has(id.toLowerCase()));
}

export function evaluateAudit(opts: {
  findings: AuditFinding[];
  exceptions: AuditException[];
  ecosystem: string;
  nowUtc?: string;
  parseError?: string;
}): EvaluateResult {
  const nowUtc = opts.nowUtc ?? utcToday();
  const errors: string[] = [];
  if (opts.parseError) {
    errors.push(`malformed audit JSON (fail closed): ${opts.parseError}`);
    return { ok: false, unapproved: [], excepted: [], reported: [], errors };
  }

  const reported: AuditFinding[] = [];
  const excepted: AuditFinding[] = [];
  const unapproved: AuditFinding[] = [];

  for (const finding of opts.findings) {
    const sev = finding.severity.toLowerCase();
    if (!FAIL_SEVERITIES.has(sev)) {
      reported.push(finding);
      continue;
    }
    const match = opts.exceptions.find((ex) => exceptionMatches(finding, ex, opts.ecosystem, nowUtc));
    if (match) excepted.push(finding);
    else unapproved.push(finding);
  }

  return {
    ok: unapproved.length === 0 && errors.length === 0,
    unapproved,
    excepted,
    reported,
    errors,
  };
}

export function formatResult(result: EvaluateResult): string {
  const lines: string[] = [];
  if (result.errors.length) {
    lines.push('ERRORS:');
    for (const e of result.errors) lines.push(`  ${e}`);
  }
  if (result.unapproved.length) {
    lines.push('UNAPPROVED high/critical findings:');
    for (const f of result.unapproved) {
      lines.push(`  ${f.package} ${f.id} ${f.severity}`);
    }
  }
  if (result.excepted.length) {
    lines.push('EXCEPTIONS (approved, unexpired):');
    for (const f of result.excepted) {
      lines.push(`  ${f.package} ${f.id} ${f.severity}`);
    }
  }
  if (result.reported.length) {
    lines.push('reported moderate/low (non-blocking):');
    for (const f of result.reported) {
      lines.push(`  ${f.package} ${f.id} ${f.severity}`);
    }
  }
  if (!lines.length) lines.push('no high/critical findings');
  return lines.join('\n');
}

export function findRepoRoot(start = process.cwd()): string {
  let dir = resolve(start);
  for (let i = 0; i < 10; i++) {
    if (
      existsSync(join(dir, '.github', 'dependency-audit-exceptions.json')) ||
      existsSync(join(dir, 'AGENTS.md'))
    ) {
      return dir;
    }
    const parent = dirname(dir);
    if (parent === dir) break;
    dir = parent;
  }
  return resolve(start);
}

export function defaultExceptionsPath(repoRoot = findRepoRoot()): string {
  return join(repoRoot, '.github', 'dependency-audit-exceptions.json');
}

export function loadExceptionsFile(path: string): unknown {
  return JSON.parse(readFileSync(path, 'utf8'));
}

function argValue(argv: string[], flag: string): string | undefined {
  const i = argv.indexOf(flag);
  if (i >= 0) return argv[i + 1];
  return undefined;
}

async function captureCommand(cmd: string[], cwd: string): Promise<{ stdout: string; stderr: string; exitCode: number }> {
  const proc = Bun.spawn(cmd, { cwd, stdout: 'pipe', stderr: 'pipe' });
  const stdout = await new Response(proc.stdout).text();
  const stderr = await new Response(proc.stderr).text();
  const exitCode = await proc.exited;
  return { stdout, stderr, exitCode };
}

async function runBunAuditJson(cwd: string): Promise<string> {
  const { stdout, stderr } = await captureCommand(['bun', 'audit', '--json'], cwd);
  const raw = stdout.trim() ? stdout : stderr;
  if (!raw.trim()) {
    throw new Error(`bun audit --json produced no output in ${cwd}\n${stderr}`);
  }
  return raw;
}

export async function main(argv = process.argv.slice(2)): Promise<number> {
  const cmd = argv[0];
  const exceptionsPath = argValue(argv, '--exceptions') ?? defaultExceptionsPath();
  const nowUtc = argValue(argv, '--now') ?? utcToday();

  if (!cmd || cmd === '-h' || cmd === '--help') {
    console.error(`usage:
  bun scripts/ci/dependency-audit.ts bun --json <file>
  bun scripts/ci/dependency-audit.ts pip --json <file>
  bun scripts/ci/dependency-audit.ts bun --cwd <dir>
  bun scripts/ci/dependency-audit.ts exceptions-validate`);
    return 2;
  }

  let exceptionsRaw: unknown;
  try {
    exceptionsRaw = loadExceptionsFile(exceptionsPath);
  } catch (err) {
    console.error(`failed to load exceptions ${exceptionsPath}: ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }
  const validated = validateExceptionsFile(exceptionsRaw, nowUtc);
  if (cmd === 'exceptions-validate') {
    if (!validated.ok) {
      console.error(validated.errors.join('\n'));
      return 1;
    }
    console.log(`exceptions-validate: ${validated.exceptions.length} unexpired exception(s)`);
    return 0;
  }

  if (!validated.ok) {
    // Expired/malformed exceptions fail the gate even when unused.
    console.error(validated.errors.join('\n'));
    return 1;
  }

  if (cmd !== 'bun' && cmd !== 'pip') {
    console.error(`unknown command: ${cmd}`);
    return 2;
  }

  const jsonPath = argValue(argv, '--json');
  const cwd = argValue(argv, '--cwd');
  let raw: string;
  try {
    if (jsonPath) {
      raw = readFileSync(jsonPath, 'utf8');
    } else if (cmd === 'bun' && cwd) {
      raw = await runBunAuditJson(resolve(cwd));
    } else {
      console.error('need --json <file> or bun --cwd <dir>');
      return 2;
    }
  } catch (err) {
    console.error(`malformed audit JSON (fail closed): ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }

  let findings: AuditFinding[];
  try {
    findings = parseAuditJson(cmd, raw);
  } catch (err) {
    console.error(`malformed audit JSON (fail closed): ${err instanceof Error ? err.message : String(err)}`);
    return 1;
  }

  const ecosystem = cmd === 'pip' ? 'pypi' : 'npm';
  const result = evaluateAudit({
    findings,
    exceptions: validated.exceptions,
    ecosystem,
    nowUtc,
  });
  const text = formatResult(result);
  if (result.ok) console.log(text);
  else console.error(text);
  return result.ok ? 0 : 1;
}

if (import.meta.main) {
  main().then((code) => process.exit(code));
}
