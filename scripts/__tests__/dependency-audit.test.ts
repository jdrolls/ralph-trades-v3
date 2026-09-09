/**
 * Dependency-audit gate (#1708).
 *
 * Inline fixtures only — no network. Parser covers bun's current --json
 * object (package → alerts[]) plus pip-audit v2 JSON.
 */
import { describe, expect, test } from 'bun:test';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  evaluateAudit,
  parseAuditJson,
  parseBunAuditJson,
  parsePipAuditJson,
  validateExceptionsFile,
  type AuditException,
  type AuditFinding,
} from '../ci/dependency-audit';

const NOW = '2026-09-09';

const HIGH_HONO: AuditFinding = {
  package: 'hono',
  id: 'GHSA-8j4g-w8fx-2239',
  severity: 'high',
};

function exception(overrides: Partial<AuditException> = {}): AuditException {
  return {
    ecosystem: 'npm',
    package: 'hono',
    ids: ['GHSA-8j4g-w8fx-2239'],
    reason: 'dev-only fixture exception reviewed 2026-09-09',
    expires: '2026-12-08',
    ...overrides,
  };
}

const BUN_CURRENT_JSON = {
  hono: [
    {
      id: 1130733,
      url: 'https://github.com/advisories/GHSA-8j4g-w8fx-2239',
      title: 'Hono: ReDoS in CORS middleware via Access-Control-Request-Headers',
      severity: 'high',
      vulnerable_versions: '<4.12.34',
    },
  ],
  'brace-expansion': [
    {
      id: 1130588,
      url: 'https://github.com/advisories/GHSA-mh99-v99m-4gvg',
      title: 'brace-expansion: DoS via unbounded expansion length',
      severity: 'moderate',
      vulnerable_versions: '<1.1.17',
    },
  ],
};

const NPM_ADVISORIES_JSON = {
  advisories: {
    'GHSA-8j4g-w8fx-2239': {
      severity: 'high',
      module_name: 'hono',
      url: 'https://github.com/advisories/GHSA-8j4g-w8fx-2239',
      packages: ['hono'],
    },
  },
};

const BUN_ARRAY_JSON = [
  {
    name: 'hono',
    severity: 'high',
    url: 'https://github.com/advisories/GHSA-8j4g-w8fx-2239',
  },
];

const PIP_V2_JSON = {
  dependencies: [
    {
      name: 'requests',
      version: '2.31.0',
      vulns: [
        {
          id: 'PYSEC-2023-74',
          aliases: ['CVE-2023-32681', 'GHSA-j8r2-6x86-q33q'],
          fix_versions: ['2.32.0'],
        },
      ],
    },
    {
      name: 'safe-pkg',
      version: '1.0.0',
      vulns: [],
    },
  ],
};

describe('parse bun audit JSON shapes', () => {
  test('current bun --json object keyed by package', () => {
    const findings = parseBunAuditJson(BUN_CURRENT_JSON);
    expect(findings.some((f) => f.package === 'hono' && f.id === 'GHSA-8j4g-w8fx-2239' && f.severity === 'high')).toBe(true);
    expect(findings.some((f) => f.package === 'brace-expansion' && f.id === 'GHSA-mh99-v99m-4gvg')).toBe(true);
  });

  test('npm-like advisories object', () => {
    const findings = parseBunAuditJson(NPM_ADVISORIES_JSON);
    expect(findings).toEqual([
      expect.objectContaining({ package: 'hono', id: 'GHSA-8j4g-w8fx-2239', severity: 'high' }),
    ]);
  });

  test('array of {name, severity, url}', () => {
    const findings = parseBunAuditJson(BUN_ARRAY_JSON);
    expect(findings).toEqual([
      expect.objectContaining({ package: 'hono', id: 'GHSA-8j4g-w8fx-2239', severity: 'high' }),
    ]);
  });

  test('empty bun audit object is clean', () => {
    expect(parseBunAuditJson({})).toEqual([]);
    expect(parseAuditJson('bun', '{}')).toEqual([]);
  });
});

describe('parse pip-audit v2 JSON', () => {
  test('dependencies[].vulns[] with missing severity treated as high', () => {
    const findings = parsePipAuditJson(PIP_V2_JSON);
    expect(findings).toHaveLength(1);
    expect(findings[0]).toEqual(
      expect.objectContaining({
        package: 'requests',
        id: 'PYSEC-2023-74',
        severity: 'high',
      }),
    );
    expect(findings[0].aliases).toEqual(
      expect.arrayContaining(['CVE-2023-32681', 'GHSA-j8r2-6x86-q33q']),
    );
  });
});

describe('evaluateAudit gate', () => {
  test('1. unapproved high finding fails', () => {
    const r = evaluateAudit({ findings: [HIGH_HONO], exceptions: [], ecosystem: 'npm', nowUtc: NOW });
    expect(r.ok).toBe(false);
    expect(r.unapproved).toEqual([HIGH_HONO]);
  });

  test('2. same finding with valid unexpired exception passes', () => {
    const r = evaluateAudit({
      findings: [HIGH_HONO],
      exceptions: [exception()],
      ecosystem: 'npm',
      nowUtc: NOW,
    });
    expect(r.ok).toBe(true);
    expect(r.excepted).toHaveLength(1);
    expect(r.unapproved).toHaveLength(0);
  });

  test('3. same finding with expired exception fails', () => {
    const r = evaluateAudit({
      findings: [HIGH_HONO],
      exceptions: [exception({ expires: '2026-09-09' })],
      ecosystem: 'npm',
      nowUtc: NOW,
    });
    expect(r.ok).toBe(false);
    expect(r.unapproved).toHaveLength(1);
  });

  test('4. moderate-only findings pass', () => {
    const r = evaluateAudit({
      findings: [{ package: 'hono', id: 'GHSA-aaaa-bbbb-cccc', severity: 'moderate' }],
      exceptions: [],
      ecosystem: 'npm',
      nowUtc: NOW,
    });
    expect(r.ok).toBe(true);
    expect(r.unapproved).toHaveLength(0);
    expect(r.reported).toHaveLength(1);
  });

  test('5. critical finding treated like high (fails unless excepted)', () => {
    const crit: AuditFinding = { package: 'next', id: 'GHSA-h25m-26qc-wcjf', severity: 'critical' };
    const fail = evaluateAudit({ findings: [crit], exceptions: [], ecosystem: 'npm', nowUtc: NOW });
    expect(fail.ok).toBe(false);
    const pass = evaluateAudit({
      findings: [crit],
      exceptions: [exception({ package: 'next', ids: ['GHSA-h25m-26qc-wcjf'] })],
      ecosystem: 'npm',
      nowUtc: NOW,
    });
    expect(pass.ok).toBe(true);
  });

  test('6. exceptions-validate fails when an exception expires even if unused', () => {
    const r = validateExceptionsFile(
      { version: 1, exceptions: [exception({ expires: '2026-01-01', package: 'unused-pkg' })] },
      NOW,
    );
    expect(r.ok).toBe(false);
    expect(r.errors.some((e) => /expired/i.test(e))).toBe(true);
  });

  test('7. malformed audit JSON fails closed', () => {
    expect(() => parseAuditJson('bun', 'this is not json {{{')).toThrow();
    const r = evaluateAudit({
      findings: [],
      exceptions: [],
      ecosystem: 'npm',
      nowUtc: NOW,
      parseError: 'Unexpected token',
    });
    expect(r.ok).toBe(false);
    expect(r.errors.some((e) => /parse|malformed|fail closed/i.test(e))).toBe(true);
  });

  test('8. exception that does not match package/id does not suppress the finding', () => {
    const r = evaluateAudit({
      findings: [HIGH_HONO],
      exceptions: [exception({ package: 'next', ids: ['GHSA-h25m-26qc-wcjf'] })],
      ecosystem: 'npm',
      nowUtc: NOW,
    });
    expect(r.ok).toBe(false);
    expect(r.unapproved).toHaveLength(1);
  });
});

describe('CLI subprocess exit codes', () => {
  const script = join(import.meta.dir, '..', 'ci', 'dependency-audit.ts');

  test('bun --json unapproved high exits 1', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'dep-audit-'));
    const jsonPath = join(dir, 'audit.json');
    writeFileSync(jsonPath, JSON.stringify(BUN_CURRENT_JSON));
    const exceptionsPath = join(dir, 'exceptions.json');
    writeFileSync(exceptionsPath, JSON.stringify({ version: 1, exceptions: [] }));
    const proc = Bun.spawn(
      ['bun', script, 'bun', '--json', jsonPath, '--exceptions', exceptionsPath],
      { stdout: 'pipe', stderr: 'pipe' },
    );
    const exit = await proc.exited;
    expect(exit).toBe(1);
  });

  test('bun --json with matching unexpired exception exits 0', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'dep-audit-'));
    const jsonPath = join(dir, 'audit.json');
    writeFileSync(jsonPath, JSON.stringify(BUN_CURRENT_JSON));
    const exceptionsPath = join(dir, 'exceptions.json');
    writeFileSync(
      exceptionsPath,
      JSON.stringify({
        version: 1,
        exceptions: [exception({ ids: ['GHSA-8j4g-w8fx-2239'] })],
      }),
    );
    const proc = Bun.spawn(
      ['bun', script, 'bun', '--json', jsonPath, '--exceptions', exceptionsPath],
      { stdout: 'pipe', stderr: 'pipe' },
    );
    const exit = await proc.exited;
    expect(exit).toBe(0);
  });

  test('exceptions-validate exits 1 on expired unused exception', async () => {
    const dir = mkdtempSync(join(tmpdir(), 'dep-audit-'));
    const exceptionsPath = join(dir, 'exceptions.json');
    writeFileSync(
      exceptionsPath,
      JSON.stringify({
        version: 1,
        exceptions: [exception({ expires: '2020-01-01', package: 'stale' })],
      }),
    );
    const proc = Bun.spawn(
      ['bun', script, 'exceptions-validate', '--exceptions', exceptionsPath],
      { stdout: 'pipe', stderr: 'pipe' },
    );
    const exit = await proc.exited;
    expect(exit).toBe(1);
  });
});
