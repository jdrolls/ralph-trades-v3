import {
  chmodSync,
  copyFileSync,
  lstatSync,
  readFileSync,
  readlinkSync,
  renameSync,
  statSync,
  symlinkSync,
  unlinkSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { basename, resolve } from "node:path";

const EXPECTED_HOOKS_PATH = ".githooks";
const PRE_PUSH_HOOK = "pre-push";
const MANAGED_PRE_PUSH_HOOK = "ralph-pre-push.ts";

type GitResult = {
  exitCode: number | null;
  stderr: string;
  stdout: string;
};

type PrePushState = "legacy" | "managed" | "missing";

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

function isMissingError(error: unknown): boolean {
  return error instanceof Error && "code" in error && error.code === "ENOENT";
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

function prePushPaths(hooksDirectory: string): { installedHook: string; managedHook: string } {
  return {
    installedHook: resolve(hooksDirectory, PRE_PUSH_HOOK),
    managedHook: resolve(hooksDirectory, MANAGED_PRE_PUSH_HOOK),
  };
}

function inspectPrePush(hooksDirectory: string, trackedHook: string): PrePushState {
  const { installedHook, managedHook } = prePushPaths(hooksDirectory);
  let installedStat: ReturnType<typeof lstatSync>;
  try {
    installedStat = lstatSync(installedHook);
  } catch (error) {
    if (isMissingError(error)) {
      return "missing";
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

  const resolvedTarget = resolve(hooksDirectory, linkTarget);
  if (resolvedTarget === resolve(managedHook)) {
    return "managed";
  }
  if (resolvedTarget === resolve(trackedHook)) {
    return "legacy";
  }

  throw new Error(
    `refusing to overwrite pre-push symlink at ${installedHook}; it points to ${JSON.stringify(linkTarget)}, not this installer's managed hook or the tracked hook ${trackedHook}.`,
  );
}

function assertManagedPathIsSafe(hooksDirectory: string, prePushState: PrePushState): void {
  const { managedHook } = prePushPaths(hooksDirectory);
  let managedStat: ReturnType<typeof lstatSync>;
  try {
    managedStat = lstatSync(managedHook);
  } catch (error) {
    if (isMissingError(error)) {
      if (prePushState === "managed") {
        throw new Error(`managed pre-push symlink points to a missing file: ${managedHook}`);
      }
      return;
    }
    throw new Error(
      `cannot inspect managed pre-push hook at ${managedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  if (prePushState !== "managed") {
    throw new Error(`refusing to overwrite existing unmanaged file at managed hook path: ${managedHook}`);
  }
  if (!managedStat.isFile() || managedStat.isSymbolicLink()) {
    const kind = managedStat.isDirectory() ? "directory" : managedStat.isSymbolicLink() ? "symlink" : "non-regular entry";
    throw new Error(`managed pre-push hook is not a regular file (${kind}): ${managedHook}`);
  }
}

function temporaryPath(directory: string, destination: string): string {
  return resolve(directory, `.${basename(destination)}.${process.pid}.${randomUUID()}.tmp`);
}

function atomicallyReplaceManagedCopy(hooksDirectory: string, trackedHook: string): void {
  const { managedHook } = prePushPaths(hooksDirectory);
  const temporaryHook = temporaryPath(hooksDirectory, managedHook);
  const trackedMode = statSync(trackedHook).mode & 0o777;

  try {
    copyFileSync(trackedHook, temporaryHook);
    chmodSync(temporaryHook, trackedMode);
    renameSync(temporaryHook, managedHook);
  } catch (error) {
    try {
      unlinkSync(temporaryHook);
    } catch (cleanupError) {
      if (!isMissingError(cleanupError)) {
        throw new Error(
          `could not update managed pre-push hook at ${managedHook}: ${error instanceof Error ? error.message : String(error)}; could not remove temporary file ${temporaryHook}: ${cleanupError instanceof Error ? cleanupError.message : String(cleanupError)}`,
        );
      }
    }
    throw new Error(
      `could not update managed pre-push hook at ${managedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
}

function atomicallyInstallManagedLink(hooksDirectory: string): void {
  const { installedHook, managedHook } = prePushPaths(hooksDirectory);
  const temporaryLink = temporaryPath(hooksDirectory, installedHook);

  try {
    symlinkSync(basename(managedHook), temporaryLink);
    renameSync(temporaryLink, installedHook);
  } catch (error) {
    try {
      unlinkSync(temporaryLink);
    } catch (cleanupError) {
      if (!isMissingError(cleanupError)) {
        throw new Error(
          `could not install managed pre-push symlink at ${installedHook}: ${error instanceof Error ? error.message : String(error)}; could not remove temporary link ${temporaryLink}: ${cleanupError instanceof Error ? cleanupError.message : String(cleanupError)}`,
        );
      }
    }
    throw new Error(
      `could not install managed pre-push symlink at ${installedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
}

function assertInstalledHook(hooksDirectory: string, trackedHook: string): void {
  const { installedHook, managedHook } = prePushPaths(hooksDirectory);
  const state = inspectPrePush(hooksDirectory, trackedHook);
  if (state !== "managed") {
    throw new Error(`pre-push symlink was not created at ${installedHook}`);
  }

  const managedStat = statSync(managedHook);
  if (!managedStat.isFile() || (managedStat.mode & 0o111) === 0) {
    throw new Error(`managed pre-push hook is not an executable regular file: ${managedHook}`);
  }
  if (!readFileSync(managedHook).equals(readFileSync(trackedHook))) {
    throw new Error(`managed pre-push hook content does not match tracked hook: ${managedHook}`);
  }
}

function installPrePushHook(hooksDirectory: string, trackedHook: string): boolean {
  const prePushState = inspectPrePush(hooksDirectory, trackedHook);
  assertManagedPathIsSafe(hooksDirectory, prePushState);
  atomicallyReplaceManagedCopy(hooksDirectory, trackedHook);

  if (prePushState !== "managed") {
    atomicallyInstallManagedLink(hooksDirectory);
  }

  assertInstalledHook(hooksDirectory, trackedHook);
  return prePushState !== "managed";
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
  const installed = installPrePushHook(hooksDirectory, trackedHook);

  console.log(
    installed
      ? `Installed managed pre-push hook in ${hooksDirectory}.`
      : `Managed pre-push hook in ${hooksDirectory} is up to date.`,
  );
}

try {
  main();
} catch (error) {
  console.error(`Git hook installation failed: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(1);
}
