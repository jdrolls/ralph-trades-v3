import { afterEach, describe, expect, test } from 'bun:test';
import { renderReport } from '../check_copy_trade_silent.ts';

const originalToken = process.env.TELEGRAM_BOT_TOKEN;
const originalChat = process.env.TELEGRAM_CHAT_ID;
afterEach(() => {
  if (originalToken === undefined) delete process.env.TELEGRAM_BOT_TOKEN;
  else process.env.TELEGRAM_BOT_TOKEN = originalToken;
  if (originalChat === undefined) delete process.env.TELEGRAM_CHAT_ID;
  else process.env.TELEGRAM_CHAT_ID = originalChat;
});

const opts = { dryRun: true, noTelegram: true, staleDays: 7, minAgeHours: 48 };

function syntheticRow(id: number) {
  return {
    id,
    account_name: `APEX2573690000${String(id).padStart(4, '0')}`,
    firm: 'apex',
    sim_account_id: id,
    sim_account: `SimCT-Apex-${id}`,
    status: 'eval',
    created: '2026-06-01',
    age_days: 100,
    lifetime_fills: 12,
    last_fill_date: '2026-08-01',
    sim_master_fills_7d: 3,
  };
}

describe('renderReport Telegram cap (#1761)', () => {
  test('many silent rows stay under 1500 chars with tag-complete output', () => {
    const rows = Array.from({ length: 200 }, (_, i) => syntheticRow(i + 1));
    const { telegramHtml } = renderReport(rows, opts);
    expect(telegramHtml.length).toBeLessThanOrEqual(1500);
    // Tag-complete: no raw slice may orphan an opening/closing tag.
    for (const tag of ['b', 'code']) {
      const open = telegramHtml.match(new RegExp(`<${tag}>`, 'g'))?.length ?? 0;
      const close = telegramHtml.match(new RegExp(`</${tag}>`, 'g'))?.length ?? 0;
      expect(open).toBe(close);
    }
    expect(telegramHtml).toContain('more silent account(s) omitted');
  });

  test('a pathological lone oversized row is tag-stripped, not mid-tag sliced', () => {
    const huge = syntheticRow(1);
    huge.account_name = 'X'.repeat(2000);
    const { telegramHtml } = renderReport([huge], opts);
    expect(telegramHtml.length).toBeLessThanOrEqual(1500);
    const open = telegramHtml.match(/<b>/g)?.length ?? 0;
    const close = telegramHtml.match(/<\/b>/g)?.length ?? 0;
    expect(open).toBe(close);
  });

  test('small result sets are rendered whole', () => {
    const rows = [syntheticRow(1), syntheticRow(2)];
    const { telegramHtml } = renderReport(rows, opts);
    expect(telegramHtml).toContain('Copy-trade silent: 2 account(s) detected');
    expect(telegramHtml).not.toContain('omitted');
    expect(telegramHtml).toContain('APEX25736900000001');
    expect(telegramHtml).toContain('APEX25736900000002');
  });
});
