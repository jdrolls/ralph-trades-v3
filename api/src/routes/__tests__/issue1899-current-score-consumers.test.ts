import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const apiRoot = resolve(import.meta.dir, '..', '..', '..');
const consumerFiles = [
  'src/routes/leaderboard.ts',
  'src/routes/prop-farm.ts',
  'src/routes/risk.ts',
  'src/routes/scaling.ts',
  'src/routes/winners.ts',
];

describe('#1899 no-fallback score consumers', () => {
  test('API score SQL uses the current-only publication view', () => {
    for (const relative of consumerFiles) {
      const source = readFileSync(resolve(apiRoot, relative), 'utf8');
      const sqlBlocks = [...source.matchAll(/sql`([\s\S]*?)`/g)]
        .map((match) => match[1])
        .filter((block) => /winner_firm_scores/i.test(block));
      for (const block of sqlBlocks) {
        expect(block).not.toMatch(/(?:FROM|JOIN)\s+winner_firm_scores\b(?!_current)/i);
        expect(block).not.toMatch(/LEFT\s+JOIN\s+winner_firm_scores\b(?!_current)/i);
      }
      expect(source).toContain('winner_firm_scores_current');
    }
  });
});
