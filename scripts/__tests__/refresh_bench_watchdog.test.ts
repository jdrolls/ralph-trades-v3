import { describe, expect, test, afterEach } from 'bun:test';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveWatchdogSec } from '../refresh_bench.ts';

// ---------------------------------------------------------------------------
// Unit: resolveWatchdogSec — fail-SAFE env parsing (issue #619 ISC-3).
// A bad/missing env value must fall back to the default, NEVER disable the cap.
// ---------------------------------------------------------------------------
describe('resolveWatchdogSec', () => {
  const DEFAULT = 1800;

  test('undefined → default', () => {
    expect(resolveWatchdogSec(undefined)).toBe(DEFAULT);
  });
  test('empty / whitespace → default', () => {
    expect(resolveWatchdogSec('')).toBe(DEFAULT);
    expect(resolveWatchdogSec('   ')).toBe(DEFAULT);
  });
  test('valid positive integer → that value', () => {
    expect(resolveWatchdogSec('60')).toBe(60);
    expect(resolveWatchdogSec('1')).toBe(1);
    expect(resolveWatchdogSec('7200')).toBe(7200);
  });
  test('garbage → default (fail-safe, never uncapped)', () => {
    expect(resolveWatchdogSec('abc')).toBe(DEFAULT);
    expect(resolveWatchdogSec('NaN')).toBe(DEFAULT);
  });
  test('zero / negative → default (fail-safe, never uncapped)', () => {
    expect(resolveWatchdogSec('0')).toBe(DEFAULT);
    expect(resolveWatchdogSec('-5')).toBe(DEFAULT);
  });
});

// ---------------------------------------------------------------------------
// Integration: the watchdog kills a SYNCHRONOUS busy loop (issue #619 ISC-1/2).
//
// This reproduces #619's exact failure mode: a `while(true){}` that pins the main
// thread at 100% CPU. The event loop is fully starved, so an in-thread setTimeout
// could NEVER fire — only the separate-OS-process watchdog can kill it. The test
// passing IS the proof the design defeats a CPU-pinned hang.
// ---------------------------------------------------------------------------
describe('installWatchdog — separate-process kill of a CPU-pinned hang', () => {
  let dir: string | null = null;
  const modulePath = join(import.meta.dir, '..', 'refresh_bench.ts');

  afterEach(() => {
    if (dir) { try { rmSync(dir, { recursive: true, force: true }); } catch { /* ignore */ } dir = null; }
  });

  test('SIGKILLs a synchronous busy loop and fails loud on stderr', async () => {
    dir = mkdtempSync(join(tmpdir(), 'wd-busy-'));
    const scratch = join(dir, 'busyloop.ts');
    // Install a 1s watchdog, then spin synchronously forever. No await, no yield.
    writeFileSync(scratch, [
      `import { installWatchdog } from ${JSON.stringify(modulePath)};`,
      `installWatchdog(1);`,
      `let x = 0;`,
      `while (true) { x = (x + 1) % 2147483647; }`,
      `void x;`,
    ].join('\n'));

    const proc = Bun.spawn(['bun', 'run', scratch], { stdin: 'ignore', stdout: 'ignore', stderr: 'pipe' });
    // Safety net so a regression (watchdog never fires) cannot hang the suite forever.
    const timer = setTimeout(() => { try { proc.kill('SIGTERM'); } catch { /* */ } }, 12_000);
    const exitCode = await proc.exited;
    clearTimeout(timer);
    const stderr = await new Response(proc.stderr).text();

    // Killed by the watchdog's SIGKILL (signalCode 'SIGKILL' or exit 137), NOT by
    // our 12s SIGTERM safety net (which would be signalCode 'SIGTERM' / exit 143).
    const killedByWatchdog = proc.signalCode === 'SIGKILL' || exitCode === 137;
    expect(killedByWatchdog).toBe(true);
    expect(proc.signalCode).not.toBe('SIGTERM');
    // Fail-loud signal present.
    expect(stderr).toContain('WATCHDOG');
    expect(stderr).toContain('#619');
  }, 20_000);

  test('clear() lets a fast clean run finish without being killed', async () => {
    dir = mkdtempSync(join(tmpdir(), 'wd-clean-'));
    const scratch = join(dir, 'clean.ts');
    // Arm a long (30s) watchdog, immediately clear it, exit 0 well within 30s.
    // If clear() failed to tear down the child, the process would be killed at 30s;
    // if the child kept the loop alive, the run would not exit promptly.
    writeFileSync(scratch, [
      `import { installWatchdog } from ${JSON.stringify(modulePath)};`,
      `const wd = installWatchdog(30);`,
      `wd.clear();`,
      `process.stdout.write('done');`,
      `process.exit(0);`,
    ].join('\n'));

    const start = Date.now();
    const proc = Bun.spawn(['bun', 'run', scratch], { stdin: 'ignore', stdout: 'pipe', stderr: 'ignore' });
    const exitCode = await proc.exited;
    const elapsedMs = Date.now() - start;
    const stdout = await new Response(proc.stdout).text();

    expect(exitCode).toBe(0);
    expect(proc.signalCode).toBeNull();
    expect(stdout).toContain('done');
    // Promptly: nowhere near the 30s cap (proves clear() tore the child down and
    // the watchdog did not keep the parent's loop alive).
    expect(elapsedMs).toBeLessThan(15_000);
  }, 20_000);
});
