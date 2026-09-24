import {
  chmodSync,
  copyFileSync,
  lstatSync,
  readFileSync,
  readlinkSync,
  renameSync,
  statSync,
  unlinkSync,
} from "node:fs";
import { randomUUID } from "node:crypto";
import { basename, resolve } from "node:path";

const EXPECTED_HOOKS_PATH = ".githooks";
const PRE_PUSH_HOOK = "pre-push";
const LEGACY_MANAGED_PRE_PUSH_HOOK = "ralph-pre-push.ts";
const OWNERSHIP_MARKER = "ownership marker: ralph-pre-push-managed-v1";
const HOOK_MODE = 0o755;

type GitResult = {
  exitCode: number | null;
  stderr: string;
  stdout: string;
};

type PrePushState = "missing" | "current" | "replaceable";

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

function assertTrackedHook(repoRoot: string): string {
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
  if (!readFileSync(hookPath).includes(OWNERSHIP_MARKER)) {
    throw new Error(`tracked hook does not contain the required ownership marker: ${hookPath}`);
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

function existingRegularHookIsOwned(installedHook: string, trackedContents: Buffer): boolean {
  const existingContents = readFileSync(installedHook);
  return existingContents.equals(trackedContents) || existingContents.includes(OWNERSHIP_MARKER);
}

function isPreviousInstallerSymlink(hooksDirectory: string, installedHook: string, trackedHook: string): boolean {
  let linkTarget: string;
  try {
    linkTarget = readlinkSync(installedHook);
  } catch (error) {
    throw new Error(
      `cannot read existing pre-push symlink at ${installedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  const resolvedTarget = resolve(hooksDirectory, linkTarget);
  return (
    resolvedTarget === resolve(trackedHook) ||
    resolvedTarget === resolve(hooksDirectory, LEGACY_MANAGED_PRE_PUSH_HOOK)
  );
}

function inspectPrePush(hooksDirectory: string, trackedHook: string): PrePushState {
  const installedHook = resolve(hooksDirectory, PRE_PUSH_HOOK);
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

  if (installedStat.isSymbolicLink()) {
    if (isPreviousInstallerSymlink(hooksDirectory, installedHook, trackedHook)) {
      return "replaceable";
    }
    throw new Error(`refusing to overwrite unrelated pre-push symlink at ${installedHook}`);
  }

  if (!installedStat.isFile()) {
    const kind = installedStat.isDirectory() ? "directory" : "non-regular entry";
    throw new Error(`refusing to overwrite existing pre-push ${kind}: ${installedHook}`);
  }

  const trackedContents = readFileSync(trackedHook);
  if (!existingRegularHookIsOwned(installedHook, trackedContents)) {
    throw new Error(`refusing to overwrite existing unowned pre-push file: ${installedHook}`);
  }

  const existingMode = installedStat.mode & 0o777;
  return readFileSync(installedHook).equals(trackedContents) && existingMode === HOOK_MODE
    ? "current"
    : "replaceable";
}

function temporaryPath(directory: string, destination: string): string {
  return resolve(directory, `.${basename(destination)}.${process.pid}.${randomUUID()}.tmp`);
}

function atomicallyInstallHook(hooksDirectory: string, trackedHook: string): void {
  const installedHook = resolve(hooksDirectory, PRE_PUSH_HOOK);
  const temporaryHook = temporaryPath(hooksDirectory, installedHook);

  try {
    copyFileSync(trackedHook, temporaryHook);
    chmodSync(temporaryHook, HOOK_MODE);
    renameSync(temporaryHook, installedHook);
  } catch (error) {
    try {
      unlinkSync(temporaryHook);
    } catch (cleanupError) {
      if (!isMissingError(cleanupError)) {
        throw new Error(
          `could not install pre-push hook at ${installedHook}: ${error instanceof Error ? error.message : String(error)}; could not remove temporary file ${temporaryHook}: ${cleanupError instanceof Error ? cleanupError.message : String(cleanupError)}`,
        );
      }
    }
    throw new Error(
      `could not install pre-push hook at ${installedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }
}

function assertInstalledHook(hooksDirectory: string, trackedHook: string): void {
  const installedHook = resolve(hooksDirectory, PRE_PUSH_HOOK);
  let installedStat: ReturnType<typeof lstatSync>;
  try {
    installedStat = lstatSync(installedHook);
  } catch (error) {
    throw new Error(
      `installed pre-push hook is missing or cannot be inspected: ${installedHook}: ${error instanceof Error ? error.message : String(error)}`,
    );
  }

  if (!installedStat.isFile() || installedStat.isSymbolicLink()) {
    throw new Error(`installed pre-push hook is not a regular file: ${installedHook}`);
  }
  if ((installedStat.mode & 0o111) === 0) {
    throw new Error(`installed pre-push hook is not executable: ${installedHook}`);
  }
  if ((installedStat.mode & 0o777) !== HOOK_MODE) {
    throw new Error(`installed pre-push hook mode is not ${HOOK_MODE.toString(8)}: ${installedHook}`);
  }
  if (!readFileSync(installedHook).equals(readFileSync(trackedHook))) {
    throw new Error(`installed pre-push hook content does not match tracked hook: ${installedHook}`);
  }
}

function installPrePushHook(hooksDirectory: string, trackedHook: string): PrePushState {
  const previousState = inspectPrePush(hooksDirectory, trackedHook);
  if (previousState !== "current") {
    atomicallyInstallHook(hooksDirectory, trackedHook);
  }
  assertInstalledHook(hooksDirectory, trackedHook);
  return previousState;
}

function main(): void {
  const repoRoot = requireGit(["rev-parse", "--show-toplevel"]);
  const scriptRepoRoot = resolve(import.meta.dir, "..");
  if (resolve(repoRoot) !== scriptRepoRoot) {
    throw new Error(
      `installer belongs to ${scriptRepoRoot}, but Git resolved the current repository as ${repoRoot}. Run it from this clone.`,
    );
  }

  const trackedHook = assertTrackedHook(repoRoot);
  const hooksDirectory = effectiveHooksDirectory(repoRoot);
  const previousState = installPrePushHook(hooksDirectory, trackedHook);

  const message =
    previousState === "missing"
      ? "Installed"
      : previousState === "current"
        ? "Already current"
        : "Updated";
  console.log(`${message} managed pre-push hook in ${hooksDirectory}.`);
}

try {
  main();
} catch (error) {
  console.error(`Git hook installation failed: ${error instanceof Error ? error.message : String(error)}`);
  process.exit(1);
}
