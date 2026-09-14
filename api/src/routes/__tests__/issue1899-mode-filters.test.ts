import { describe, expect, test } from 'bun:test';
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

const routesDir = resolve(import.meta.dir, '..');

function runsSqlBlocks(file: string): string[] {
  const source = readFileSync(resolve(routesDir, file), 'utf8');
  return [...source.matchAll(/sql`([\s\S]*?)`/g)]
    .map((match) => match[1])
    .filter((block) => /(?:FROM|JOIN)\s+runs\b/i.test(block));
}

describe('#1899 discovery objective mode boundaries', () => {
  test('engine runs queries explicitly admit only eval and pa modes', () => {
    const blocks = runsSqlBlocks('engine.ts');
    expect(blocks.length).toBeGreaterThan(0);
    for (const block of blocks) {
      expect(block).toMatch(/optimization_mode\s+IN\s*\(\s*'eval'\s*,\s*'pa'\s*\)/i);
    }
  });

  test('bandit state requires and filters one explicit mode', () => {
    const source = readFileSync(resolve(routesDir, 'engine.ts'), 'utf8');
    const endpoint = source.slice(
      source.indexOf("router.get('/api/bandits'"),
      source.indexOf("router.get('/api/regimes'"),
    );
    expect(endpoint).toContain("parseEnum(c.req.query('mode'), MODES");
    expect(endpoint).toContain('AND b.mode = ${mode}');
    expect(endpoint).not.toContain("sql``");
  });

  test('health freshness and known throughput exclude unknown modes', () => {
    const blocks = runsSqlBlocks('health.ts');
    expect(blocks.length).toBeGreaterThan(0);
    const known = blocks.filter((block) => /optimization_mode\s+IN\s*\(\s*'eval'\s*,\s*'pa'\s*\)/i.test(block));
    expect(known.length).toBeGreaterThan(0);
    expect(readFileSync(resolve(routesDir, 'health.ts'), 'utf8')).toMatch(
      /optimization_mode\s+IS\s+NULL\s+OR\s+optimization_mode\s+NOT\s+IN\s*\(\s*'eval'\s*,\s*'pa'\s*\)/i,
    );
  });

  test('winner-backed run consumers bind source mode explicitly', () => {
    for (const file of ['leaderboard.ts', 'winners.ts', 'prop-farm.ts']) {
      const blocks = runsSqlBlocks(file);
      expect(blocks.length).toBeGreaterThan(0);
      for (const block of blocks) {
        expect(block).toMatch(/optimization_mode\s*=\s*/i);
      }
    }
  });
});
