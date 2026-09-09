import { afterEach, expect, spyOn, test } from 'bun:test';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import {
  configureTelegramEmission,
  postTelegram,
} from '../refresh_bench.ts';

const originalSpawn = Bun.spawn.bind(Bun);
const originalToken = process.env.TELEGRAM_BOT_TOKEN;
const originalChat = process.env.TELEGRAM_CHAT_ID;
let restoreSpawn: (() => void) | undefined;
let temporary: string | undefined;
afterEach(() => {
  restoreSpawn?.();
  configureTelegramEmission(false);
  if (temporary) rmSync(temporary, { recursive: true, force: true });
  if (originalToken === undefined) delete process.env.TELEGRAM_BOT_TOKEN;
  else process.env.TELEGRAM_BOT_TOKEN = originalToken;
  if (originalChat === undefined) delete process.env.TELEGRAM_CHAT_ID;
  else process.env.TELEGRAM_CHAT_ID = originalChat;
});

// Issue #1761 bug class: a string `stdin:` makes Bun.spawn throw
// synchronously before notify.sh starts — the bench digest/ALERT would be a
// true silent drop (the catch only stderr-writes). Pins the byte transport.

test('refresh_bench alert passes exact Unicode HTML through real Bun child stdin', async () => {
  process.env.TELEGRAM_BOT_TOKEN = 'fixture';
  process.env.TELEGRAM_CHAT_ID = 'fixture';
  configureTelegramEmission(true);
  temporary = mkdtempSync(join(tmpdir(), 'refresh-bench-tg-'));
  const output = join(temporary, 'payload');
  const html = '<b>[refresh_bench ALERT]</b>\nseat → retired 🪑\n$HOME `literal`';
  const mock = spyOn(Bun, 'spawn').mockImplementation((command: any, options: any) => {
    expect(command).toContain('--message-stdin');
    return originalSpawn(['sh', '-c', 'cat > "$1"', 'fixture', output], options) as any;
  });
  restoreSpawn = () => mock.mockRestore();
  await postTelegram(html, 'WARNING');
  expect(readFileSync(output, 'utf8')).toBe(html);
});

test('refresh_bench alert surfaces notifier failure on stderr path', async () => {
  process.env.TELEGRAM_BOT_TOKEN = 'fixture';
  process.env.TELEGRAM_CHAT_ID = 'fixture';
  configureTelegramEmission(true);
  const mock = spyOn(Bun, 'spawn').mockImplementation((_command: any, options: any) =>
    originalSpawn(['sh', '-c', 'cat >/dev/null; exit 7'], options) as any);
  restoreSpawn = () => mock.mockRestore();
  // postTelegram returns void and stderr-writes the failure; pin the exact
  // production message so a non-zero notify exit cannot pass silently.
  const stderrLines: string[] = [];
  const originalWrite = process.stderr.write.bind(process.stderr);
  const writeSpy = spyOn(process.stderr, 'write').mockImplementation(
    ((chunk: any) => {
      stderrLines.push(String(chunk));
      return true;
    }) as any,
  );
  try {
    await postTelegram('fixture', 'WARNING');
  } finally {
    writeSpy.mockRestore();
  }
  expect(stderrLines.join('')).toContain('refresh_bench: Telegram POST failed: notify.sh exited 7');
});
