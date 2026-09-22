import { describe, expect, test } from 'bun:test';
import { EventEmitter } from 'node:events';
import { verifyServerCopierRoute } from './copier-coverage';

class FakeChild extends EventEmitter {
  stdout = new EventEmitter();
  kill() { return true; }
}

describe('server Copier coverage adapter', () => {
  test('uses the repository reconciler and accepts its broker contract without equating it to the DB instrument ID', async () => {
    const child = new FakeChild();
    let scriptPath = '';
    const result = verifyServerCopierRoute(
      { master: 'SimCT-1', instrument: 'CL.v.0', follower: 'PA-1', firm: 'apex' }, 100,
      ((_command: string, args: string[]) => {
        scriptPath = args[0];
        queueMicrotask(() => {
          child.stdout.emit('data', Buffer.from(JSON.stringify({ verdict: 'mirrorable', route: { requested_master: 'SimCT-1', follower: ' PA-1 ', follower_on: true, resolved_contract: 'CL 11-26' } })));
          child.emit('close', 0);
        });
        return child as never;
      }) as never,
    );
    await expect(result).resolves.toEqual({ ok: true, route: { verdict: 'mirrorable', requested_master: 'SimCT-1', follower: ' PA-1 ', follower_on: true, resolved_contract: 'CL 11-26' } });
    expect(await Bun.file(scriptPath).exists()).toBe(true);
  });

  test('fails closed for a missing Python-resolved broker contract', async () => {
    const child = new FakeChild();
    const result = verifyServerCopierRoute(
      { master: 'SimCT-1', instrument: 'CL.v.0', follower: 'PA-1', firm: 'apex' }, 100,
      (() => {
        queueMicrotask(() => {
          child.stdout.emit('data', Buffer.from(JSON.stringify({ verdict: 'mirrorable', route: { requested_master: 'SimCT-1', follower: 'PA-1', follower_on: true, resolved_contract: ' ' } })));
          child.emit('close', 0);
        });
        return child as never;
      }) as never,
    );
    await expect(result).resolves.toEqual({ ok: false, detail: 'exact copier route is missing, unarmed, or has the wrong contract' });
  });

  test('rejects a mirrorable JSON receipt when the subprocess fails', async () => {
    const child = new FakeChild();
    const result = verifyServerCopierRoute({ master: 'SimCT-1', instrument: 'CL.v.0', follower: 'PA-1', firm: 'apex' }, 100,
      (() => {
        queueMicrotask(() => {
          child.stdout.emit('data', Buffer.from(JSON.stringify({ verdict: 'mirrorable', route: { requested_master: 'SimCT-1', follower: 'PA-1', follower_on: true, resolved_contract: 'CL 11-26' } })));
          child.emit('close', 1);
        });
        return child as never;
      }) as never);
    expect((await result).ok).toBe(false);
  });

  test('the HTTP activation implementation never invokes the Bun CLI', async () => {
    const source = await Bun.file(new URL('../routes/live.ts', import.meta.url)).text();
    expect(source).not.toMatch(/(?:Bun\.)?spawn\s*\(/);
    expect(source).not.toMatch(/child_process|operator-activate\s*\(/);
  });
});
