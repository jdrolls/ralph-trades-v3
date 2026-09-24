import { lstatSync, readlinkSync, statSync, symlinkSync } from "node:fs";
import { relative, resolve } from "node:path";

const EXPECTED_HOOKS_PATH = ".githooks";
const PRE_PUSH_HOOK = "pre-push";

type GitResult = {
  exitCode: number | null;
  stderr: string;
  stdout: string;
};

function runGit(args: string[]): GitResult {
  let result: ReturnType<typeof Bun.spawnSync>;

  try {
    result = Bun.spawnSync(["git", ...args], {
      stdout: "pipe",
      stderr: "pipe",
    });
  } catch (error) {
    throw new Error(
      `git ${args.join(" ")} could not start: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  return {
    exitCode: result.exitCode,
    stderr: new TextDecoder().decode(result.stderr).trim(),
    stdout: new TextDecoder().decode(result.stdout).trim(),
  };
}

function requireGit(args: string[]): string {
  const result = runGit(args);
  if (result.exitCode !== 0) {
    throw new Error(
      `git ${args.join(" ")} failed${result.exitCode === null ? "" : ` with exit ${result.exitCode}`}: ${result.stderr || result.stdout || "no error output"}`,
    );
  }
  return result.stdout;
}

function assertDirectory(path: string, label: string): void {
  let pathStat: ReturnType<typeof statSync>;
  try {
    pathStat = statSync(path);
  } catch (error) {
    throw new Error(
      `${label} does not exist or cannot be inspected: ${path}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  if (!pathStat.isDirectory()) {
    throw new Error(`${label} is not a directory: ${path}`);
  }
}

function assertExecutableHook(repoRoot: string): string {
  const hookPath = resolve(repoRoot, EXPECTED_HOOKS_PATH, PRE_PUSH_HOOK);
  let hookStat: ReturnType<typeof statSync>;
  try {
    hookStat = statSync(hookPath);
  } catch (error) {
    throw new Error(
      `tracked hook is missing or cannot be inspected: ${hookPath}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  if (!hookStat.isFile()) {
    throw new Error(`tracked hook is not a regular file: ${hookPath}`);
  }
  if ((hookStat.mode & 0o111) === 0) {
    throw new Error(`tracked hook is not executable: ${hookPath}. Restore its executable bit before installing.`);
  }

  return hookPath;
}

function configuredHooksPath(): string | undefined {
  const result = runGit(["config", "--get", "core.hooksPath"]);
  if (result.exitCode === 1 && result.stdout.length === 0 && result.stderr.length === 0) {
    return undefined;
  }
  if (result.exitCode !== 0) {
    throw new Error(
      `git config --get core.hooksPath failed with exit ${result.exitCode ?? "unknown"}: ${result.stderr || result.stdout || "no error output"}`,
    );
  }
  if (result.stdout.length === 0) {
    throw new Error("core.hooksPath is configured with an empty value; refusing to infer a hooks directory.");
  }

  return result.stdout;
}

function effectiveHooksDirectory(repoRoot: string): string {
  const configuredPath = configuredHooksPath();
  const directory =
    configuredPath === undefined
      ? resolve(process.cwd(), requireGit(["rev-parse", "--git-path", "hooks"]))
      : resolve(repoRoot, configuredPath);
  assertDirectory(directory, configuredPath === undefined ? "Git hooks directory" : "configured core.hooksPath directory");
  return directory;
}

function assertPrePushLink(hooksDirectory: string, trackedHook: string): boolean {
  const installedHook = resolve(hooksDirectory, PRE_PUSH_HOOK);
  let installedStat: ReturnType<typeof lstatSync>;
  try {
    installedStat = lstatSync(installedHook);
  } catch (error) {
    if (error instanceof Error && "code" in error && error.code === "ENOENT") {
      return false;
    }
    throw new Error(
      `cannot inspect existing pre-push hook at ${installedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  if (!installedStat.isSymbolicLink()) {
    const kind = installedStat.isDirectory() ? "directory" : installedStat.isFile() ? "file" : "non-symlink entry";
    throw new Error(`refusing to overwrite existing pre-push ${kind}: ${installedHook}`);
  }

  let linkTarget: string;
  try {
    linkTarget = readlinkSync(installedHook);
  } catch (error) {
    throw new Error(
      `cannot read existing pre-push symlink at ${installedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  if (resolve(hooksDirectory, linkTarget) !== resolve(trackedHook)) {
    throw new Error(
      `refusing to overwrite pre-push symlink at ${installedHook}; it points to ${JSON.stringify(linkTarget)}, not the tracked hook ${trackedHook}.`,
    );
  }

  return true;
}

function installPrePushLink(hooksDirectory: string, trackedHook: string): boolean {
  if (assertPrePushLink(hooksDirectory, trackedHook)) {
    return false;
  }

  const installedHook = resolve(hooksDirectory, PRE_PUSH_HOOK);
  const linkTarget = relative(hooksDirectory, trackedHook);
  try {
    symlinkSync(linkTarget, installedHook);
  } catch (error) {
    throw new Error(
      `could not install pre-push symlink at ${installedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  if (!assertPrePushLink(hooksDirectory, trackedHook)) {
    throw new Error(`pre-push symlink was not created at ${installedHook}`);
  }
  return true;
}

function main(): void {
  const repoRoot = requireGit(["rev-parse", "--show-toplevel"]);
  const scriptRepoRoot = resolve(import.meta.dir, "..");
  if (resolve(repoRoot) !== scriptRepoRoot) {
    throw new Error(
      `installer belongs to ${scriptRepoRoot}, but Git resolved the current repository as ${repoRoot}. Run it from this clone.`,
    );
  }

  const trackedHook = assertExecutableHook(repoRoot);
  const hooksDirectory = effectiveHooksDirectory(repoRoot);
  const installed = installPrePushLink(hooksDirectory, trackedHook);

  console.log(
    installed
      ? `Installed pre-push symlink in ${hooksDirectory} pointing to ${trackedHook}.`
      : `Pre-push symlink in ${hooksDirectory} already points to ${trackedHook}.`,
  );
}

try {
  main();
} catch (error) {
  console.error(`Git hook installation failed: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(1);
}
