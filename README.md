# q7m4v9

## Experiment on `experimental/distributed-cef`

Pushes to this branch test a small native C++ project on both platforms. Two workers compile eight objects. A ninth file depends on six of them through a generated file. The test fails if preparation compiles those six early. Worker zero imports its sibling’s results, finishes the ninth file, links an executable and runs it. This uses the Ninja revision from Chromium 156. The test measures the handoff only.

To start a clean CEF trial, push a commit on this branch with a subject starting with `[cef-trial] ` (including the space). Both native tests must pass first. This opt-in applies only to that push. GitHub only lists a manual dispatch if the workflow is registered on the default branch.

For a Windows-only trial, start the subject with `[cef-windows] `. This runs the Windows native test followed by the 35-worker Windows build. No Mac jobs are scheduled.

Windows x64 applies [Void's extension patch](scripts/void-actions.patch) after the CEF hooks and checks the resulting DLL export before packaging. The private C ABI `uintptr_t void_cef_extension_action_v1(int browser_id, const char* extension_id, int operation)` runs on the CEF UI thread. Operation 0 invokes the toolbar button and 1 invokes a menu entry. Send these only for explicit user actions. Both return 1 on dispatch and 0 on failure. Operation 2 returns the existing popup HWND or zero without running the action. The caller must validate window ownership before positioning it. The host supplies the CEF browser identifier of the active pane, never a URL or a DevTools target. Only the Void process skips Chromium's extra post-install success window. Chromium handles permissions and installation.

1. Each OS checks for a matching prepared tree. On a miss it fetches and patches the pinned sources and saves the Ninja manifests. The planner finds the largest group of independent objects across dependency layers. It builds prerequisites only for that group. Compiles that depend on those objects stay in the final Ninja build. The planner reports the split and checks the worker schedule with a dry run. Counts describe objects, not elapsed time.
2. Workers restore the same checksummed snapshot, verify the checkout path, build definitions and toolchain, then compile disjoint groups of objects. The trial requests 35 Windows jobs and 5 Apple Silicon jobs, using up to 40 concurrent standard runners on GitHub Pro. Each platform starts its workers when its own preparation finishes. Actual concurrency depends on GitHub capacity and other account activity. For a manual dispatch alongside a baseline, clear `exclusive` to request 34 Windows jobs and 4 Mac jobs.
3. Part zero keeps its checkout through linking. It waits for the other partitions in the same run and platform. It checks SHA-256, plan identity, exact file lists and the bytes of the local objects before importing the remote objects. It removes the imported compilation rules from the disposable Ninja files, checks that the objects remain inputs, then runs the original targets and codec checks. Compilation, waiting and linking share a 355-minute job limit. This workflow never writes the baseline cache, tags or releases.

New prepared trees expire after seven days. A trial can reuse one with eight hours left from a completed run of this workflow on this repository and branch. The key covers the CEF pins, privacy rules, preparation scripts, platform toolchain, host image, build options, worker count and plan format. Bump the format in `scripts/seed_lookup.py` when the planner changes the prepared tree or manifest contract. Test edits and scheduling changes do not invalidate the tree. Workers still verify the source run, revision, snapshot key, hashes, paths and toolchain. Use a commit subject beginning with `[cef-trial] [clean]` or the manual clean option to bypass reuse.

Distributed Windows workers apply the extension patch on restore. Only the two listed C++ sources may change. Both corresponding objects must be absent from the prepared tree. The plan digest includes the resulting source hashes. The initial CEF 156 snapshots have a narrowly scoped migration that also requires matching runner inputs, artifact digest, source run and revision.

Budget separately for the first build on a new image. A warm run skips the checkout and prerequisite compilation but still downloads and extracts the prepared tree. A cold run builds the prerequisites and writes one checksummed zstd stream. The reader also accepts older multipart archives.

To compare schedulers without another Chromium checkout, extract `cef-graph.zip` from the `graph-<platform>` artifact. From the extracted directory with the matching Ninja on PATH, run `python /path/to/scripts/scatter.py inspect cefclient` for Mac. Append `bootstrap bootstrapc` for Windows. This reads manifests only and reports object counts. Graphs and final `trial-build-*` archives expire after seven days. A graph does not contain compiled work.

Worker artifacts expire after one day. If a worker fails, its siblings continue and upload their results. Rerun failed jobs within the retention window. Each job must finish individually within its timeout. A failed partition starts over. The trial does not checkpoint inside a partition or during initial prerequisite compilation.

If the worker code itself needs a repair, a normal GitHub retry runs the original commit. To rebuild one platform's complete worker matrix from its saved tree, start a commit subject with `[cef-resume] windows64 RUN_ID ARTIFACT_ID SHA256` or use `macosarm64`. Supply the two numeric IDs and the 64 lowercase hex digits from the original seed artifact's digest. This path accepts only a verified snapshot from this branch, workflow and repository after scheduling or test changes. The other platform may still be in progress. It checks the source revision, snapshot identity, platform, worker count and toolchain, and stops on a mismatch without falling back to a fresh checkout. Use this for failed matrices, since it starts all partitions for that platform.

For timing, compare elapsed time from each seed job's start to that platform's link completion with the baseline for the same CEF pin. Include queues, packaging and transfers. The last worker to finish determines when the linker can start. Faster compilation alone does not imply a faster release.

Run `python scripts/test_scatter.py` with Python 3.11+ and Ninja on PATH or set `NINJA_BIN`. These local checks use a stand-in compiler to test graph handling and rejection of bad worker output. The hosted tests use Clang.

## Baseline on main

Build scripts for the desktop browser engine. This is an experimental CEF distribution. The scripts do not build the browser UI.

## Build

Use **Actions → Build CEF → Run workflow** on main. The defaults build Windows x64 and macOS arm64 in parallel on standard GitHub-hosted runners. Each target uses all its available CPU cores. To retry a single target, enter just `windows64` or `macosarm64`. Intel Mac support is available separately as `macosx64`.

A lightweight check verifies pinned patches against the affected Chromium files first. Full builds then check out the pinned CEF commit, apply the patches, run CEF’s hooks and check the patches again. They enable proprietary codecs and PGO, check for H.264 and AAC decoder objects and upload the archives with build arguments, hashes and the patch manifest. Compilation alone does not establish playback, privacy or release readiness.

**Run platform preparation only on disposable GitHub-hosted VMs.** It removes unused SDKs and tools to make space. Do not run it on a development machine.

Each platform saves a compressed, checksummed build tree before its six-hour job expires. The next job verifies and restores the tree and resumes Ninja. Failed uploads can lose work since the previous checkpoint. Prefer GitHub’s **Re-run failed jobs**. For a new run at the same commit, supply the original run ID, a single platform and the two-digit part from a surviving `cef-state-<platform>-<part>` artifact. Completed builds save objects for incremental builds on the same branch. Use **clean** for a fresh build.

## Privacy and updates

The [patch manifest](privacy/upstream.json) pins five upstream [ungoogled-chromium](https://github.com/ungoogled-software/ungoogled-chromium) patches covering Autofill crowdsourcing, remote avatars, GAIA authentication, WebRTC log uploads and variations seed fetching. Google API credentials are blank. This is a subset. There is no guarantee of zero Google traffic. No blanket domain substitution or removal of Safe Browsing, certificate updates or sandboxing is intended. Verify network behavior, sign-in, settings, permissions and media playback on both systems before distribution.

Run `python scripts/privacy.py check` with Python 3.11+ and Git for the small source compatibility check. A hash mismatch, branch mismatch or rejected patch stops the build.

**Watch CEF** checks the pinned upstream branch every six hours and opens an issue on changes. It does not automatically release binaries. Review Chromium security notices separately because CEF updates can lag. Review the proposed version and full revision from the check, update `CEF_VERSION` and `CEF_COMMIT` together, then run Build CEF. For a branch change review SDKs, privacy pins and the [CEF schedule](https://chromiumembedded.github.io/cef/branches_and_building). Branch 8078 is due for replacement in early January 2027.

**Draft release** accepts a successful main build run ID, checks both archives and creates an unpublished draft. Test the build, review notices and applicable codec licenses before publishing. GitHub Actions artifacts on a public project are accessible to signed-in users even without a release.

## Sources

Based on [Kodein](https://github.com/KodeinKoders/BoCEFwPC/tree/42a8ca6d7c7820e40da139c0820a3d2260946937) with Mac support from [Dray](https://github.com/monorepo-labs/dray-cef/tree/8600246928fbc7d61d175f8778cb7ecae39ebcf7). See [original notes](KODEIN.adoc) for the upstream design. The workflows in this repository differ. See [script license](LICENSE) and [privacy patch license](privacy/LICENSE.ungoogled-chromium). Chromium and CEF retain their own licenses.
