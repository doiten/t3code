#!/usr/bin/env node
import * as NodeRuntime from "@effect/platform-node/NodeRuntime";
import * as NodeServices from "@effect/platform-node/NodeServices";
import * as HostProcess from "@t3tools/shared/HostProcess";
import { cliArchiveFileName, cliReleaseAssetUrl, parseChecksums } from "@t3tools/shared/cliRelease";
import * as Effect from "effect/Effect";
import * as FileSystem from "effect/FileSystem";
import * as Option from "effect/Option";
import * as Path from "effect/Path";
import * as Schema from "effect/Schema";
import * as Command from "effect/cli/Command";
import * as Flag from "effect/cli/Flag";
import * as Hex from "effect/encoding/Hex";
import * as ChildProcess from "effect/process/ChildProcess";
import * as ChildProcessSpawner from "effect/process/ChildProcessSpawner";

import { vitePlusCommand } from "./check-changed-command.ts";
import { windowsSystemTar } from "./lib/windows-tar.ts";

class JiraBuildError extends Schema.TaggedError<JiraBuildError>()("JiraBuildError", {
  message: Schema.String,
}) {}

const sha256 = Effect.fn("jira.sha256")(function* (file: string) {
  const fs = yield* FileSystem.FileSystem;
  const bytes = yield* fs.readFile(file);
  const digest = yield* Effect.promise(() => crypto.subtle.digest("SHA-256", bytes.slice()));
  return Hex.encode(new Uint8Array(digest));
});

const encodeFixedForward = Schema.encodeEffect(
  Schema.fromJsonString(
    Schema.Struct({ version: Schema.String, before: Schema.String, after: Schema.String }),
  ),
);

// The desktop updates independently of the Jira runtime. Ship only the version-matched
// tunnel module, with its exact stock counterpart for the optional Windows companion.
export const buildFixedForward = Effect.fn("jira.buildFixedForward")(function* (
  root: string,
  version: string,
  output: string,
) {
  const fs = yield* FileSystem.FileSystem;
  const path = yield* Path.Path;
  const spawner = yield* ChildProcessSpawner.ChildProcessSpawner;
  const scratch = yield* fs.makeTempDirectoryScoped({ prefix: "t3-tunnel-" });
  const desktop = path.join(root, "apps/desktop");
  const stockPath = path.join(scratch, "LoopbackTunnel.ts");
  const upstream = yield* spawner.string(
    ChildProcess.make("git", ["show", `v${version}:apps/desktop/src/preview/LoopbackTunnel.ts`], {
      cwd: root,
    }),
  );
  yield* fs.writeFileString(stockPath, upstream);
  const build = Effect.fn("jira.packTunnel")(function* (baseline: boolean) {
    const [bin, args] = vitePlusCommand(["pack"]);
    const code = yield* spawner.exitCode(
      ChildProcess.make(bin, args, {
        cwd: desktop,
        extendEnv: true,
        env: { T3CODE_DESKTOP_DEV: "0", T3CODE_JIRA_STOCK_TUNNEL: baseline ? stockPath : "" },
        stdout: "inherit",
        stderr: "inherit",
      }),
    );
    if (code !== 0) return yield* new JiraBuildError({ message: "Desktop pack failed" });
    const bundle = yield* fs.readFileString(path.join(desktop, "dist-electron/main.cjs"));
    const marker = "// src/preview/LoopbackTunnel.ts\n";
    const start = bundle.indexOf(marker);
    const end = bundle.indexOf("\n// src/", start + marker.length);
    if (start < 0 || end < 0 || start !== bundle.lastIndexOf(marker))
      return yield* new JiraBuildError({ message: "Cannot isolate the desktop tunnel module" });
    return bundle.slice(start, end);
  });
  const before = yield* build(true);
  const after = yield* build(false);
  if (before.includes("fixed-forward.json") || !after.includes("fixed-forward.json"))
    return yield* new JiraBuildError({ message: "Unexpected desktop tunnel build" });
  // A local bridge directory may contain a paired device, logs and task backups.
  // Fail the build if a required source disappears and never archive runtime state.
  for (const file of [
    "README.md",
    "bridge.py",
    "desktop_addon.py",
    "peer.py",
    "requirements.txt",
    "enroll.py",
    "probe.py",
    "auto/update.py",
    "auto/handoff.ps1",
    "auto/notice.ps1",
    "auto/register.ps1",
  ]) {
    const target = path.join(output, file);
    yield* fs.makeDirectory(path.dirname(target), { recursive: true });
    yield* fs.copyFile(path.join(root, "packaging/windows-orca", file), target);
  }
  yield* fs.writeFileString(
    path.join(output, "fixed-forward.json"),
    yield* encodeFixedForward({ version, before, after }),
  );
});

export const buildJiraWindows = Effect.fn("jira.buildWindows")(function* (input: {
  release: string;
  stageHome: Option.Option<string>;
}) {
  const fs = yield* FileSystem.FileSystem;
  const path = yield* Path.Path;
  const spawner = yield* ChildProcessSpawner.ChildProcessSpawner;
  const root = yield* path.fromFileUrl(new URL("..", import.meta.url));
  const version = input.release;
  if ((yield* HostProcess.Platform) !== "win32" || (yield* HostProcess.Architecture) !== "x64") {
    return yield* new JiraBuildError({ message: "Run on Windows x64." });
  }

  const run = Effect.fn("jira.run")(function* (
    command: string,
    args: readonly string[],
    cwd = root,
  ) {
    const code = yield* spawner.exitCode(
      ChildProcess.make(command, args, {
        cwd,
        extendEnv: true,
        env: { APP_VERSION: version, T3CODE_TELEMETRY_CHANNEL: "dev" },
        stdout: "inherit",
        stderr: "inherit",
      }),
    );
    if (code !== 0) {
      return yield* new JiraBuildError({ message: `${command} ${args.join(" ")} exited ${code}` });
    }
  });

  const tag = yield* spawner.string(
    ChildProcess.make(
      "git",
      ["describe", "--tags", "--match", "v[0-9]*.[0-9]*.[0-9]*", "--exclude", "*-*", "--abbrev=0"],
      { cwd: root },
    ),
  );
  if (tag.trim() !== `v${version}`) {
    return yield* new JiraBuildError({
      message: `Expected v${version}, found ${tag.trim()}. Merge the upstream release first.`,
    });
  }
  const filename = cliArchiveFileName(version, "win32-x64");
  const stem = filename.slice(0, -4);
  const output = path.join(root, "release", "jira", `v${version}`);
  const archive = path.join(output, filename);
  const scratch = yield* fs.makeTempDirectoryScoped({ prefix: "jira-build-" });
  const tar = windowsSystemTar();
  const versions = Option.map(input.stageHome, (home) => path.resolve(home, "runtime", "versions"));
  if (Option.isSome(versions) && (yield* fs.exists(path.join(versions.value, version)))) {
    return yield* new JiraBuildError({
      message: `Runtime ${version} exists. Refusing to replace it.`,
    });
  }

  yield* run(
    ...vitePlusCommand([
      "test",
      "run",
      "packages/issue-tracker-jira/src/server",
      "apps/server/src/issue/IssueTrackerConnections.test.ts",
      "apps/mobile-nitro/src/features/issues/issuePresentation.test.ts",
      "apps/desktop/src/preview/LoopbackTunnel.test.ts",
    ]),
  );
  yield* run(process.execPath, ["apps/server/scripts/cli.ts", "build-exe"]);
  yield* run(process.execPath, ["--run", "build"], path.join(root, "apps/web"));

  // Use only the version-matched native dependencies. The fork builds both executable and UI.
  const upstream = path.join(root, "release", "upstream", filename);
  yield* fs.makeDirectory(path.dirname(upstream), { recursive: true });
  const download = (name: string, file: string) =>
    run("curl.exe", [
      "-fsSL",
      "--retry",
      "2",
      "--proto",
      "=https",
      "-o",
      file,
      cliReleaseAssetUrl(version, name),
    ]);
  const sums = path.join(scratch, "SHA256SUMS");
  yield* download("SHA256SUMS", sums);
  const expected = parseChecksums(yield* fs.readFileString(sums)).get(filename);
  if (!expected)
    return yield* new JiraBuildError({ message: `No upstream checksum for ${filename}` });
  if (!(yield* fs.exists(upstream)) || (yield* sha256(upstream)) !== expected) {
    yield* download(filename, upstream);
    if ((yield* sha256(upstream)) !== expected) {
      return yield* new JiraBuildError({ message: "Upstream archive checksum mismatch." });
    }
  }
  yield* run(tar, [
    "-xf",
    upstream,
    "-C",
    scratch,
    `${stem}/node_modules`,
    `${stem}/resource-monitor`,
  ]);
  const content = path.join(scratch, stem);
  yield* fs.copyFile(path.join(root, "apps/server/dist-exe/t3.exe"), path.join(content, "t3.exe"));
  yield* fs.copy(path.join(root, "apps/web/dist"), path.join(content, "client"));
  const addon = path.join(content, "desktop-addon");
  yield* buildFixedForward(root, version, addon);
  const candidate = path.join(scratch, filename);
  yield* run(tar, ["-acf", candidate, "--exclude=*.map", "-C", scratch, stem]);
  yield* run(process.execPath, [
    "scripts/smoke-cli-archive.ts",
    "--archive",
    candidate,
    "--expect-version",
    version,
  ]);
  const hash = yield* sha256(candidate);
  yield* fs.makeDirectory(output, { recursive: true });
  yield* fs.copyFile(candidate, archive);
  yield* fs.writeFileString(path.join(output, "SHA256SUMS"), `${hash}  ${filename}\n`);
  yield* Effect.log(`Verified ${archive} (${hash})`);

  if (Option.isSome(versions)) {
    // Publish with one same-volume rename so the launcher never sees a partial runtime.
    const staging = yield* fs.makeTempDirectoryScoped({
      directory: versions.value,
      prefix: ".jira-",
    });
    yield* run(tar, ["-xf", candidate, "-C", staging]);
    const runtime = path.join(staging, stem);
    yield* fs.writeFileString(path.join(runtime, ".install-complete"), `${version}\n`);
    yield* fs.rename(runtime, path.join(versions.value, version));
    yield* Effect.log(`Staged ${version}. Apply the matching update in the app when ready.`);
  }
});

const command = Command.make(
  "jira-windows",
  {
    release: Flag.String("release").pipe(
      Flag.withSchema(Schema.String.check(Schema.isPattern(/^\d+\.\d+\.\d+$/))),
    ),
    stageHome: Flag.String("stage-home").pipe(Flag.optional),
  },
  (input) => buildJiraWindows(input).pipe(Effect.scoped),
);

if (import.meta.main) {
  Command.run(command, { version: "1.0.0" }).pipe(
    Effect.provide(NodeServices.layer),
    NodeRuntime.runMain,
  );
}
