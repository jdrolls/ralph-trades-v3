import { afterEach, expect, spyOn, test } from 'bun:test';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

// schema-snapshot-refresh.ts captures TG_TOKEN/TG_CHAT as module-level consts
// at import time, so the env fixture must be in place BEFORE the import.
// Capture originals first so afterEach restores the process's prior env.
const originalToken = process.env.TELEGRAM_BOT_TOKEN;
const originalChat = process.env.TELEGRAM_CHAT_ID;
process.env.TELEGRAM_BOT_TOKEN = 'fixture';
process.env.TELEGRAM_CHAT_ID = 'fixture';
const { postTelegram } = await import('../schema-snapshot-refresh.ts');

let restoreSpawn: (() => void) | undefined;
let temporary: string | undefined;
const originalSpawn = Bun.spawn.bind(Bun);
afterEach(() => {
  restoreSpawn?.();
  if (temporary) rmSync(temporary, { recursive: true, force: true });
  if (originalToken === undefined) delete process.env.TELEGRAM_BOT_TOKEN;
  else process.env.TELEGRAM_BOT_TOKEN = originalToken;
  if (originalChat === undefined) delete process.env.TELEGRAM_CHAT_ID;
  else process.env.TELEGRAM_CHAT_ID = originalChat;
});

// Issue #1761 bug class: a string `stdin:` makes Bun.spawn throw
// synchronously; here the catch turns it into exit 4 and the wrapper fires a
// CRITICAL schema_snapshot_refresh_failed alert (issue #1764's shape).

test('schema snapshot drift message passes exact Unicode text through real Bun child stdin', async () => {
  temporary = mkdtempSync(join(tmpdir(), 'schema-snapshot-tg-'));
  const output = join(temporary, 'payload');
  const text = '⚠️ schema-snapshot DRIFT detected\n+ added_table → dropped_column 📊';
  const mock = spyOn(Bun, 'spawn').mockImplementation((command: any, options: any) => {
    expect(command).toContain('--message-stdin');
    return originalSpawn(['sh', '-c', 'cat > "$1"', 'fixture', output], options) as any;
  });
  restoreSpawn = () => mock.mockRestore();
  expect(await postTelegram(text)).toEqual({ ok: true, status: 200, detail: 'sent' });
  expect(readFileSync(output, 'utf8')).toBe(text);
});

test('schema snapshot drift preserves notifier failure as notify.sh exit', async () => {
  const mock = spyOn(Bun, 'spawn').mockImplementation((_command: any, options: any) =>
    originalSpawn(['sh', '-c', 'cat >/dev/null; exit 7'], options) as any);
  restoreSpawn = () => mock.mockRestore();
  expect(await postTelegram('fixture')).toEqual({ ok: false, status: 0, detail: 'notify.sh exited 7' });
});
