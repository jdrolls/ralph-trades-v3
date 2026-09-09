import { afterEach, expect, spyOn, test } from 'bun:test';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { postTelegram } from '../check_copy_trade_silent.ts';

const originalSpawn = Bun.spawn.bind(Bun);
const originalToken = process.env.TELEGRAM_BOT_TOKEN;
const originalChat = process.env.TELEGRAM_CHAT_ID;
let restoreSpawn: (() => void) | undefined;
let temporary: string | undefined;
afterEach(() => {
  restoreSpawn?.();
  if (temporary) rmSync(temporary, { recursive: true, force: true });
  if (originalToken === undefined) delete process.env.TELEGRAM_BOT_TOKEN;
  else process.env.TELEGRAM_BOT_TOKEN = originalToken;
  if (originalChat === undefined) delete process.env.TELEGRAM_CHAT_ID;
  else process.env.TELEGRAM_CHAT_ID = originalChat;
});

// Issue #1761: a string `stdin:` makes Bun.spawn throw synchronously
// ("stdio must be an array of 'inherit', 'pipe', 'ignore'...") before
// notify.sh starts, so detected silent followers were never delivered and the
// wrapper fired CRITICAL daily. These tests pin the byte-transport contract.

test('copy-trade silent alert passes exact Unicode HTML through real Bun child stdin', async () => {
  process.env.TELEGRAM_BOT_TOKEN = 'fixture';
  process.env.TELEGRAM_CHAT_ID = 'fixture';
  temporary = mkdtempSync(join(tmpdir(), 'copy-trade-silent-'));
  const output = join(temporary, 'payload');
  const html = '<b>⚠️ Copy-trade silent: 1 account(s) detected</b>\n• <b>ACCT</b> — 0 fills 📉\n3 → 4';
  // Replace only the notification program. Bun still validates the production
  // stdio options and delivers the payload to a real local process; no network.
  const mock = spyOn(Bun, 'spawn').mockImplementation((command: any, options: any) => {
    expect(command).toContain('--message-stdin');
    return originalSpawn(['sh', '-c', 'cat > "$1"', 'fixture', output], options) as any;
  });
  restoreSpawn = () => mock.mockRestore();
  expect(await postTelegram(html)).toEqual({ ok: true });
  expect(readFileSync(output, 'utf8')).toBe(html);
});

test('copy-trade silent alert preserves notifier failure', async () => {
  process.env.TELEGRAM_BOT_TOKEN = 'fixture';
  process.env.TELEGRAM_CHAT_ID = 'fixture';
  const mock = spyOn(Bun, 'spawn').mockImplementation((_command: any, options: any) =>
    originalSpawn(['sh', '-c', 'cat >/dev/null; exit 7'], options) as any);
  restoreSpawn = () => mock.mockRestore();
  expect(await postTelegram('fixture')).toEqual({ ok: false, reason: 'notify.sh exited 7' });
});
