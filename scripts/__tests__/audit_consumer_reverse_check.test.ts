import { afterEach, describe, expect, test } from "bun:test";
import { chmodSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";

const repoDir = resolve(import.meta.dir, "../..");
const helper = join(repoDir, "scripts/audit_runs_today.sh");
const reverseCheck = join(repoDir, "scripts/audit_reverse_check.sh");
const scratch: string[] = [];

afterEach(() => {
  for (const path of scratch.splice(0)) rmSync(path, { recursive: true, force: true });
});

function sandbox(): string {
  const path = mkdtempSync(join(tmpdir(), "audit-consumer-1396-"));
  scratch.push(path);
  return path;
}

function run(argv: string[], env: Record<string, string> = {}) {
  return Bun.spawnSync(argv, {
    env: { ...process.env, ...env },
    stdout: "pipe",
    stderr: "pipe",
  });
}

function text(bytes: Uint8Array): string {
  return new TextDecoder().decode(bytes);
}

describe("post-market forensic consumer reverse-check (#1396)", () => {
  test("source filter distinguishes the consumer from the producer", () => {
    const dir = sandbox();
    const log = join(dir, "audit-runs.jsonl");
    const today = new Date().toISOString().slice(0, 10);
    const completedAt = `${today}T22:00:00Z`;
    const row = (source: string) => JSON.stringify({
      started_at: completedAt,
      completed_at: completedAt,
      check_type: "post_market",
      source,
      result: source === "cron" ? "ok" : "fail",
      summary: `${source} complete`,
    });

    writeFileSync(log, `${row("nightly-batch")}\n`);
    const producerOnly = run(["bash", helper, "post_market", "today", "cron"], {
      RALPH_AUDIT_LOG: log,
    });
    expect(producerOnly.exitCode).toBe(1);
    expect(text(producerOnly.stderr)).toContain("no source=cron post_market runs found");

    writeFileSync(log, `${row("nightly-batch")}\n${row("cron")}\n`);
    const consumerPresent = run(["bash", helper, "post_market", "today", "cron"], {
      RALPH_AUDIT_LOG: log,
    });
    const output = text(consumerPresent.stdout);
    expect(consumerPresent.exitCode).toBe(0);
    expect(output).toContain("src=cron");
    expect(output).not.toContain("src=nightly-batch");
  });

  test("reverse-check alerts on producer-only state and passes on a cron row", () => {
    const dir = sandbox();
    const bin = join(dir, "bin");
    const ssh = join(bin, "ssh");
    const argsLog = join(dir, "ssh.args");
    mkdirSync(bin);
    writeFileSync(ssh, `#!/usr/bin/env bash
printf '%s\\n' "$*" > "$SSH_ARGS_LOG"
if [[ "$STUB_CONSUMER_PRESENT" == "1" ]]; then
  echo 'consumer row present'
  exit 0
fi
echo 'producer row only' >&2
exit 1
`);
    chmodSync(ssh, 0o755);

    const baseEnv = {
      PATH: `${bin}:${process.env.PATH ?? ""}`,
      SSH_ARGS_LOG: argsLog,
    };
    const producerOnly = run(["bash", reverseCheck, "--dry-run"], {
      ...baseEnv,
      STUB_CONSUMER_PRESENT: "0",
    });
    expect(producerOnly.exitCode).toBe(1);
    expect(text(producerOnly.stdout)).toContain("forensic consumer DID NOT RUN");
    expect(readFileSync(argsLog, "utf8")).toContain("post_market today cron");

    const consumerPresent = run(["bash", reverseCheck, "--dry-run"], {
      ...baseEnv,
      STUB_CONSUMER_PRESENT: "1",
    });
    expect(consumerPresent.exitCode).toBe(0);
    expect(text(consumerPresent.stdout)).toContain(
      "source=cron post_market consumer entry exists",
    );
  });
});
