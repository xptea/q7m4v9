#!/usr/bin/env bash
# Per-job driver. Uses only the experiment's artifacts and disposable disk.
set -euo pipefail
# GNU tar treats a drive-letter archive path as a remote host.
if [[ "${RUNNER_OS:-}" == Windows ]]; then RUNNER_TEMP="$(cygpath -u "$RUNNER_TEMP")"; fi
source "$(dirname "${BASH_SOURCE[0]}")/cef-build.sh"
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]] ||
  fail "Only run the distributed driver on a disposable GitHub-hosted machine."
[[ "${PLATFORM:-}" == windows64 || "${PLATFORM:-}" == macosarm64 ]] || fail "Unexpected platform"
load_version
load_platform
export JOBS="$(platform_cpus)"
PARTS="$RUNNER_TEMP/scatter-parts"
if [[ "$SIZE" == sample ]]; then
  OUT="$RUNNER_TEMP/scatter-sample"
  BUILD_TARGETS=(check)
  PY=python
elif [[ "$SIZE" == cef ]]; then
  export NINJA_BIN="$NINJA"
  if [[ "$PLATFORM" == windows64 ]]; then NINJA_BIN="$(cygpath -m "$NINJA.exe")"; fi
  # Only this pinned Chromium has been checked for this SDK. Other pins use
  # the usual post-checkout detection. Always recheck the actual checkout.
  if [[ "$PLATFORM" == windows64 && "$CHROMIUM_VERSION" == 156.0.8078.149 &&
        ${SCATTER_FAST_START:-} == true && ( "$1" == configure || "$1" == worker || "$1" == restore ) ]]; then
    ensure_windows_sdk 10.0.28000.0 &
    sdk_pid=$!
  fi
else
  fail "Unknown test size"
fi

scatter() {
  (cd "$OUT" && "$PY" "$ROOT/scripts/scatter.py" "$@")
}

restore_seed() {
  if [[ "$SIZE" == cef ]]; then
    restore
    toolchain_key > "$RUNNER_TEMP/toolchain-now"
    diff -u "$OUT/scatter-toolchain" "$RUNNER_TEMP/toolchain-now"
    [[ "$(cat "$OUT/scatter-root")" == "$WORK" ]] || fail "Incompatible checkout path"
  else
    mkdir -p "$OUT"
    (cd "$STATE_DIR" && sha256 -c SHA256SUMS)
    tar -C "$OUT" -xf "$STATE_DIR/sample.tar"
  fi
}

case "$1" in
  configure)
    if [[ "$SIZE" == cef ]]; then
      fetch
      toolchain_key > "$OUT/scatter-toolchain"
      echo "$WORK" > "$OUT/scatter-root"
      scatter snapshot "$RUNNER_TEMP/cef-graph.zip"
    else
      mkdir -p "$OUT" "$STATE_DIR"
      (cd "$OUT" && "$PY" "$ROOT/scripts/scatter_fixture.py")
    fi
    ;;
  seed)
    export DEPOT_TOOLS_UPDATE=0
    scatter plan "$COUNT" "${BUILD_TARGETS[@]}"
    if [[ "$SIZE" == sample ]]; then
      [[ ! -e "$OUT/parts.ready" ]] || fail "The seed compiled the workers' objects"
      tar -C "$OUT" -cf "$STATE_DIR/sample.tar" .
      (cd "$STATE_DIR" && sha256 sample.tar > SHA256SUMS)
    fi
    echo "shards=$("$PY" -c 'import os,json; print(json.dumps(list(range(int(os.environ["COUNT"])))))')" >> "$GITHUB_OUTPUT"
    ;;
  pack)
    [[ "$SIZE" == cef ]] || fail "Only CEF uses compressed snapshots"
    save
    ;;
  worker)
    restore_seed
    export DEPOT_TOOLS_UPDATE=0
    if [[ "$SIZE" == cef && "$PLATFORM" == windows64 ]]; then
      scatter patch-actions "$ROOT/scripts/void-actions.patch"
    fi
    scatter worker "$PART" "$PARTS"
    ;;
  restore)
    restore_seed
    ;;
  link|link-local)
    export DEPOT_TOOLS_UPDATE=0
    if [[ "$1" == link-local ]]; then
      scatter link "$PARTS" --local 0
    else
      scatter link "$PARTS"
    fi
    if [[ "$SIZE" == cef ]]; then
      check_codecs
      distrib
    else
      "$OUT/demo.exe"
      echo "Native executable passed on $PLATFORM." | tee -a "$GITHUB_STEP_SUMMARY"
    fi
    ;;
  *) fail "Expected configure, seed, pack, worker, restore or link" ;;
esac
