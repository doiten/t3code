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
import { Command, Flag } from "effect/cli";
import * as Hex from "effect/encoding/Hex";
import { ChildProcess, ChildProcessSpawner } from "effect/process";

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
