import { describe, expect, test } from 'bun:test';
import { mkdtempSync, writeFileSync, readFileSync, rmSync, chmodSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

// Creds must exist BEFORE the module under test is imported — it snapshots
// process.env at load time.
process.env.TELEGRAM_BOT_TOKEN = process.env.TELEGRAM_BOT_TOKEN ?? 'stub-token';
process.env.TELEGRAM_CHAT_ID = process.env.TELEGRAM_CHAT_ID ?? 'stub-chat';

const { postTelegram } = await import('../schema-snapshot-refresh.ts');

// #1764 — postTelegram passed `stdin: text` (a raw string) to Bun.spawn, which
// throws synchronously (Bun.spawn stdin only accepts 'inherit'|'pipe'|'ignore'|
// Bun.file()|number|null). Every schema_snapshot_drift WARNING since #1314 died
// as "network failure: stdio must be an array of…", so drift was never alerted
// at its designed severity and every drift run compounded into the CRITICAL
// exit-4 wrapper alert behind issue #1764. These tests exercise the real pipe:
// the stub notifier reads stdin to EOF (exactly what notify.sh --message-stdin
// does via `MESSAGE="$(cat)"`) and the message must arrive byte-identical.

function makeStubNotifier(body: string): string {
  const dir = mkdtempSync(join(tmpdir(), 'snap-tg-stdio-'));
  const stub = join(dir, 'stub-notify.sh');
  writeFileSync(stub, `#!/usr/bin/env bash\n${body}\n`);
  chmodSync(stub, 0o755);
  return stub;
}

describe('schema_snapshot postTelegram stdin plumbing (#1764)', () => {
  test('delivers a multi-line drift message via stdin, byte-identical', async () => {
    const out = join(tmpdir(), `snap-tg-stdio-out-${process.pid}-a.txt`);
    const stub = makeStubNotifier(`cat > '${out}'`);
    try {
      const message = [
        '⚠️ schema-snapshot DRIFT detected (dora vs scripts/__tests__/fixtures/dora_schema_snapshot.txt)',
        '',
        '  +352 added',
        '  -22 removed',
        '  ~0 type-changed',
        '',
        'Functions added:',
        '  + production_capability_acquire_or_takeover_lease(p_lease_token text)',
        '… (+351 more)',
      ].join('\n');
      const result = await postTelegram(message, stub);
      expect(result.ok).toBe(true);
      expect(readFileSync(out, 'utf8')).toBe(message);
    } finally {
      rmSync(stub, { force: true });
      rmSync(out, { force: true });
    }
  });

  test('non-zero notifier exit surfaces as ok:false with the exit code', async () => {
    const stub = makeStubNotifier('exit 3');
    try {
      const result = await postTelegram('drift', stub);
      expect(result.ok).toBe(false);
      expect(result.detail).toBe('notify.sh exited 3');
    } finally {
      rmSync(stub, { force: true });
    }
  });

  test('MUTATION: a throw inside spawn is caught and reported, not fatal', async () => {
    const missing = join(tmpdir(), `snap-tg-stdio-missing-${process.pid}`);
    const result = await postTelegram('drift', missing);
    expect(result.ok).toBe(false);
    expect(result.detail).toContain('network failure');
  });
});
