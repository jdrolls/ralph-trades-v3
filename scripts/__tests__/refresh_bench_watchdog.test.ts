import { describe, expect, test, afterEach } from 'bun:test';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveWatchdogSec, installWatchdog } from '../refresh_bench.ts';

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
  test('numeric-prefixed garbage → default, NOT truncated to a tiny value', () => {
    // parseInt would yield 1 (premature kill). Strict digits-only → default.
    expect(resolveWatchdogSec('1e9')).toBe(DEFAULT);
    expect(resolveWatchdogSec('1_800')).toBe(DEFAULT);
    expect(resolveWatchdogSec('1abc')).toBe(DEFAULT);
    expect(resolveWatchdogSec('60s')).toBe(DEFAULT);
  });
  test('zero / negative → default (fail-safe, never uncapped)', () => {
    expect(resolveWatchdogSec('0')).toBe(DEFAULT);
    expect(resolveWatchdogSec('-5')).toBe(DEFAULT);
  });
  test('oversized → clamped to max, NOT overflowed to ~1ms (Forge MED)', () => {
    // setTimeout(sec*1000) overflows the 32-bit timer above ~2147483s → ~1ms kill.
    // A huge value must clamp DOWN to the 24h ceiling, never flip to an instant kill.
    expect(resolveWatchdogSec('999999999')).toBe(86400);
    expect(resolveWatchdogSec('86401')).toBe(86400);
    expect(resolveWatchdogSec('86400')).toBe(86400);
  });
});

// ---------------------------------------------------------------------------
// Unit: installWatchdog fail-CLOSED on spawn failure (issue #619, SFH/Forge HIGH).
// A watchdog that cannot start must surface armed=false (→ entrypoint exits
// non-zero) and a loud 🚨 line — NEVER a silent no-op that runs uncapped.
// ---------------------------------------------------------------------------
describe('installWatchdog — fail-closed on spawn failure', () => {
  test('spawn throw → armed=false, loud 🚨 stderr, clear() is a safe no-op', () => {
    const orig = process.stderr.write.bind(process.stderr);
    let captured = '';
    // @ts-expect-error narrow stub of stderr.write for the assertion window
    process.stderr.write = (s: string) => { captured += s; return true; };
    try {
      const throwingSpawn = (() => { throw new Error('ENOENT bun'); }) as unknown as typeof Bun.spawn;
      const wd = installWatchdog(1, throwingSpawn);
      expect(wd.armed).toBe(false);
      expect(() => wd.clear()).not.toThrow();
    } finally {
      process.stderr.write = orig;
    }
    expect(captured).toContain('🚨');
    expect(captured).toContain('refusing to run uncapped');
  });

  test('successful spawn → armed=true (cleared immediately, no lingering child)', () => {
    const wd = installWatchdog(60); // real child; tear it down at once
    try {
      expect(wd.armed).toBe(true);
    } finally {
      wd.clear();
    }
  });
});

// ---------------------------------------------------------------------------
// Unit: the watchdog child spawns via process.execPath, NOT a bare 'bun' that
// requires a $PATH lookup (issue #689). systemd user units run with a restricted
// PATH that excludes ~/.bun/bin, so a bare 'bun' argv[0] made the spawn throw
// ENOENT → armed=false → the whole refresh fail-closed every night. Capturing
// argv[0] off the injectable spawnFn pins the absolute-binary contract: it would
// FAIL against the old bare-'bun' code, and never depends on the test host's PATH.
// ---------------------------------------------------------------------------
describe('installWatchdog — spawns via process.execPath (PATH-independent, issue #689)', () => {
  test('argv[0] is the absolute bun binary (process.execPath), not bare "bun"', () => {
    let capturedArgv: string[] | null = null;
    const capturingSpawn = ((argv: string[]) => {
      capturedArgv = argv;
      // Return a minimal stub so installWatchdog's success path completes without
      // launching a real child (we only care about the argv it was handed).
      return { stdin: { end() {} }, kill() {} } as unknown as ReturnType<typeof Bun.spawn>;
    }) as unknown as typeof Bun.spawn;

    const wd = installWatchdog(1, capturingSpawn);
    try {
      expect(wd.armed).toBe(true);
      expect(capturedArgv).not.toBeNull();
      const argv = capturedArgv as unknown as string[];
      // The fix: argv[0] === process.execPath (absolute), never the bare 'bun'.
      expect(argv[0]).toBe(process.execPath);
      expect(argv[0]).not.toBe('bun');
      expect(argv[0]).toContain('/'); // absolute path, no PATH resolution needed
      // The rest of the contract is unchanged: -e <src> <pid> <timeout>.
      expect(argv[1]).toBe('-e');
      expect(argv[argv.length - 1]).toBe(String(1));
    } finally {
      wd.clear();
    }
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

  test('env override drives the kill end-to-end (REFRESH_BENCH_MAX_RUNTIME_SEC)', async () => {
    // Exercises the exact production wiring — installWatchdog(resolveWatchdogSec(
    // process.env.REFRESH_BENCH_MAX_RUNTIME_SEC)) → spawned child — so a break
    // between env-read and the kill would be caught (pr-test MED-2).
    dir = mkdtempSync(join(tmpdir(), 'wd-env-'));
    const scratch = join(dir, 'envbusy.ts');
    writeFileSync(scratch, [
      `import { installWatchdog, resolveWatchdogSec } from ${JSON.stringify(modulePath)};`,
      `installWatchdog(resolveWatchdogSec(process.env.REFRESH_BENCH_MAX_RUNTIME_SEC));`,
      `let x = 0;`,
      `while (true) { x = (x + 1) % 2147483647; }`,
      `void x;`,
    ].join('\n'));

    const proc = Bun.spawn(['bun', 'run', scratch], {
      stdin: 'ignore', stdout: 'ignore', stderr: 'pipe',
      env: { ...process.env, REFRESH_BENCH_MAX_RUNTIME_SEC: '1' },
    });
    const timer = setTimeout(() => { try { proc.kill('SIGTERM'); } catch { /* */ } }, 12_000);
    const exitCode = await proc.exited;
    clearTimeout(timer);
    const stderr = await new Response(proc.stderr).text();

    const killedByWatchdog = proc.signalCode === 'SIGKILL' || exitCode === 137;
    expect(killedByWatchdog).toBe(true);
    expect(proc.signalCode).not.toBe('SIGTERM');
    expect(stderr).toContain('WATCHDOG');
  }, 20_000);

  test('child EOF-bails (no orphan) when the parent exits WITHOUT clear()', async () => {
    // The design's central no-orphan claim: on parent death the child's stdin pipe
    // EOFs → child exits, even though the parent never called clear() (pr-test MED-1).
    dir = mkdtempSync(join(tmpdir(), 'wd-orphan-'));
    const scratch = join(dir, 'noclear.ts');
    // Arm a 60s watchdog, print our pid, exit 0 WITHOUT clearing.
    writeFileSync(scratch, [
      `import { installWatchdog } from ${JSON.stringify(modulePath)};`,
      `installWatchdog(60);`,
      `process.stdout.write(String(process.pid));`,
      `process.exit(0);`,
    ].join('\n'));

    const proc = Bun.spawn(['bun', 'run', scratch], { stdin: 'ignore', stdout: 'pipe', stderr: 'ignore' });
    const parentPid = (await new Response(proc.stdout).text()).trim();
    await proc.exited; // parent gone

    // The watchdog child's argv ends with "<parentPid> 60"; poll for it to vanish.
    const marker = ` ${parentPid} 60`;
    let lingering = true;
    for (let i = 0; i < 10; i++) {
      const ps = Bun.spawn(['ps', '-Aww', '-o', 'command='], { stdout: 'pipe', stderr: 'ignore' });
      await ps.exited;
      const out = await new Response(ps.stdout).text();
      lingering = out.split('\n').some((l) => l.includes('-e') && l.includes(marker));
      if (!lingering) break;
      await Bun.sleep(400);
    }
    expect(lingering).toBe(false);
  }, 20_000);
});
