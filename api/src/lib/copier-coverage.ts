import { spawn, type ChildProcess } from 'node:child_process';
import { existsSync } from 'node:fs';
import { dirname, join } from 'node:path';

export type CopierRoute = {
  requested_master?: string;
  observed_master?: string;
  follower?: string;
  follower_on?: boolean;
  resolved_contract?: string;
  verdict?: string;
};
export type CopierCoverage = { ok: true; route: CopierRoute } | { ok: false; detail: string };
export type CopierSpawn = (command: string, args: string[], options: { cwd: string; stdio: ['ignore', 'pipe', 'pipe']; env: NodeJS.ProcessEnv }) => ChildProcess;

function parseLastJson(stdout: string): CopierRoute | null {
  for (const line of stdout.trim().split(/\r?\n/).reverse()) {
    try {
      const parsed: unknown = JSON.parse(line);
      if (parsed && typeof parsed === 'object') {
        const route = (parsed as Record<string, unknown>).route;
        if (route && typeof route === 'object') return { ...(route as CopierRoute), verdict: String((parsed as Record<string, unknown>).verdict ?? '') };
      }
    } catch { /* A reconciler may emit diagnostics before its final JSON line. */ }
  }
  return null;
}

function resolveRepositoryRoot(): string | null {
  // Bun bundles this module into api/dist, so import.meta.url cannot reliably
  // identify the checkout at runtime. The service runs from either the repo or
  // api/ directory; an explicit process-owned override supports other layouts.
  const candidates = [process.env.RALPH_REPO_DIR, process.cwd(), dirname(process.cwd())]
    .filter((value): value is string => typeof value === 'string' && value.trim().length > 0);
  return candidates.find((candidate) => existsSync(join(candidate, 'scripts', 'copier_coverage_reconcile.py'))) ?? null;
}

/**
 * Server-owned Copier preflight. The caller supplies only identities resolved
 * from the database; executable, XML source, environment, and host remain
 * process-owned and cannot be selected by HTTP input.
 */
export async function verifyServerCopierRoute(
  route: { master: string; instrument: string; follower: string; firm: string },
  timeoutMs = 6_000,
  spawnImpl: CopierSpawn = spawn as unknown as CopierSpawn,
): Promise<CopierCoverage> {
  const root = resolveRepositoryRoot();
  if (!root) return { ok: false, detail: 'server-owned Copier reconciler is unavailable' };
  const args = [join(root, 'scripts', 'copier_coverage_reconcile.py'), '--check-seat', route.master,
    '--check-instrument', route.instrument, '--check-follower', route.follower, '--check-firm', route.firm, '--json'];
  let child: ChildProcess;
  try {
    const enginePython = join(root, 'engine', '.venv', 'bin', 'python3');
    const python = existsSync(enginePython) ? enginePython : 'python3';
    child = spawnImpl(python, args, { cwd: root, stdio: ['ignore', 'pipe', 'pipe'], env: { ...process.env } });
  } catch {
    return { ok: false, detail: 'copier coverage command could not be started' };
  }
  return await new Promise((resolve) => {
    let stdout = '';
    let stderr = '';
    let settled = false;
    const finish = (result: CopierCoverage) => { if (!settled) { settled = true; clearTimeout(timer); resolve(result); } };
    child.stdout?.on('data', (chunk: Buffer) => { stdout += chunk.toString(); });
    child.stderr?.on('data', (chunk: Buffer) => { stderr = (stderr + chunk.toString()).slice(-8192); });
    child.once('error', () => finish({ ok: false, detail: 'copier coverage command could not be started' }));
    child.once('close', (code) => {
      if (code !== 0) {
        // Never echo arbitrary Python/SQL diagnostics, which may contain credentials.
        const detail = stderr.includes('ModuleNotFoundError')
          ? 'copier coverage dependency unavailable; provision the engine virtual environment'
          : `copier coverage command failed (exit ${code ?? 'signal'})`;
        finish({ ok: false, detail }); return;
      }
      const observed = parseLastJson(stdout);
      const exact = observed?.verdict === 'mirrorable'
        && observed.requested_master === route.master
        && observed.follower?.trim().toLowerCase() === route.follower.trim().toLowerCase()
        && observed.follower_on === true
        // The Python reconciler resolves a broker contract (for example,
        // `CL 11-26`), while the winner stores a database instrument identity
        // (for example, `CL.v.0`). They are intentionally different domains.
        // Python is the contract authority; require only its nonblank receipt.
        && typeof observed.resolved_contract === 'string'
        && observed.resolved_contract.trim().length > 0;
      finish(exact ? { ok: true, route: observed } : { ok: false, detail: 'exact copier route is missing, unarmed, or has the wrong contract' });
    });
    const timer = setTimeout(() => { child.kill('SIGTERM'); finish({ ok: false, detail: 'copier coverage timed out' }); }, Math.max(1, Math.min(timeoutMs, 8_000)));
  });
}
