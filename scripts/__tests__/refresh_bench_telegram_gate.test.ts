import { afterEach, describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import { configureTelegramEmission, postTelegram } from '../refresh_bench.ts';

const originalFetch = globalThis.fetch;
const originalToken = process.env.TELEGRAM_BOT_TOKEN;
const originalChatId = process.env.TELEGRAM_CHAT_ID;

afterEach(() => {
  configureTelegramEmission(false);
  globalThis.fetch = originalFetch;
  if (originalToken === undefined) delete process.env.TELEGRAM_BOT_TOKEN;
  else process.env.TELEGRAM_BOT_TOKEN = originalToken;
  if (originalChatId === undefined) delete process.env.TELEGRAM_CHAT_ID;
  else process.env.TELEGRAM_CHAT_ID = originalChatId;
});

describe('refresh_bench Telegram emission gate (#1012)', () => {
  test('does not send when credentials are inherited but --emit-telegram was not set', async () => {
    process.env.TELEGRAM_BOT_TOKEN = 'production-token';
    process.env.TELEGRAM_CHAT_ID = 'production-chat';
    let calls = 0;
    globalThis.fetch = (async () => {
      calls += 1;
      return new Response('', { status: 200 });
    }) as unknown as typeof fetch;

    await postTelegram('must remain local');

    expect(calls).toBe(0);
  });

  test('sends when the explicitly opted-in path has complete credentials', async () => {
    process.env.TELEGRAM_BOT_TOKEN = 'cron-token';
    process.env.TELEGRAM_CHAT_ID = 'cron-chat';
    const urls: string[] = [];
    globalThis.fetch = (async (input) => {
      urls.push(String(input));
      return new Response('', { status: 200 });
    }) as unknown as typeof fetch;
    configureTelegramEmission(true);

    await postTelegram('cron notification');

    expect(urls).toEqual(['https://api.telegram.org/botcron-token/sendMessage']);
  });

  test('every refresh_bench subprocess helper scrubs inherited Telegram credentials', () => {
    const helpers = [
      'refresh_bench.test.ts',
      'integration_enroll_single_pass.test.ts',
      'integration_enroll_verification_cohort.test.ts',
    ];
    for (const helper of helpers) {
      const source = readFileSync(join(import.meta.dir, helper), 'utf8');
      expect(source).toContain("TELEGRAM_BOT_TOKEN: ''");
      expect(source).toContain("TELEGRAM_CHAT_ID: ''");
    }
  });
});
