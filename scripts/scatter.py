"""Split one frozen Ninja graph. Run in a fresh disposable output directory.

Only simple, single-output C-family compile edges may be exported. The linker
uses the seed's original graph with those edges removed in its private copy.
No worker's incremental state is imported or published to the baseline.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import time
import zipfile

PLAN = Path("scatter.json")
GRAPH = Path("scatter.ninja")
OBJECT = re.compile(r"obj/[\w.+@/-]+\.(?:obj|o)", re.ASCII)
RULE = re.compile(r"(?:\w+_)?(?:cc|cxx|objc|objcxx)")
# GN prints single-output edges literally, followed by indented bindings.
EDGE = re.compile(rb"build (obj/[\w.+@/-]+\.(?:obj|o)): ([\w]+)(?:\s|$)")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def note(message):
    print(message, flush=True)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf8") as log:
            print(message, file=log)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def ninja(*args, query=False, preview=False, manifest=GRAPH):
    command = [os.environ.get("NINJA_BIN", "ninja"), "-f", str(manifest)]
    if not query:
        command += ["-j", os.environ.get("JOBS", str(os.cpu_count() or 1))]
    if preview:
        command.append("-n")
    result = subprocess.run(command + list(args), check=True, env=dict(
        os.environ, NINJA_STATUS="[%f/%t] "), stdout=subprocess.PIPE if query or preview else None)
    if result.stdout is not None:
        return result.stdout.decode("utf8").splitlines()


def goal(paths):
    # One phony aggregate keeps huge lists off the Windows command line.
    def escape(name):
        require(not any(c in name for c in "\r\n|"), f"Invalid Ninja path: {name}")
        return name.replace("$", "$$").replace(" ", "$ ").replace(":", "$:")
    GRAPH.write_text("include build.ninja\nbuild scatter_goal: phony " +
                     " ".join(map(escape, sorted(paths))) + "\n", encoding="utf8")


def targets(manifest=GRAPH):
    return {name: rule for line in ninja("-t", "targets", "all", query=True, manifest=manifest)
            for name, sep, rule in [line.rpartition(": ")] if sep}


def inputs(*names, manifest=GRAPH):
    # Chromium 156 ships Ninja 1.12, which has no -E option. Undo the
    # shell quoting of names that include spaces before matching targets.
    def normalize(name):
        if name.startswith("'") and name.endswith("'"):
            name = name[1:-1].replace("'\\''", "'")
        elif name.startswith('"') and name.endswith('"'):
            name = name[1:-1]
        return name.replace("\\", "/")
    return {normalize(n) for n in ninja("-t", "inputs", *names, query=True, manifest=manifest)}


def compile_stanzas(data):
    """Yield byte spans for ordinary object build statements only."""
    for match in re.finditer(rb"(?m)^build obj/", data):
        edge = EDGE.match(data, match.start())
        if not edge:
            continue
        end = data.find(b"\n", edge.end() - 1)
        # Include hard-wrapped lines and bindings such as defines and cflags.
        while end >= 0 and (data[end+1:end+2] in (b" ", b"\t") or
                            data[max(0, end-2):end].rstrip(b"\r").endswith(b"$")):
            end = data.find(b"\n", end + 1)
        yield (edge[1].decode(), edge[2].decode(), edge.start(),
               len(data) if end < 0 else end + 1)


def manifests():
    # Ignore bundles, generated test data, and toolchain-local graphs.
    for base in [Path("."), Path("obj")]:
        files = base.glob("*.ninja") if base == Path(".") else base.rglob("*.ninja")
        for path in files:
            if path != GRAPH and not path.is_symlink():
                yield path


def snapshot(dest):
    """A portable scheduling fixture, without the SDK, sources or compiled outputs."""
    with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as z:
        for path in Path(".").rglob("*.ninja"):
            if path != GRAPH and path.is_file() and not path.is_symlink():
                z.write(path, path.as_posix())
        require("build.ninja" in z.namelist(), "Missing build.ninja")
    note(f"Saved {dest.stat().st_size:,} bytes of Ninja manifests for offline inspection.")


def select(rules, needed):
    candidates = {}
    for path in manifests():
        for name, rule, _, _ in compile_stanzas(path.read_bytes()):
            if name in needed and RULE.fullmatch(rule) and rules.get(name) == rule:
                require(name not in candidates, f"Duplicate compile edge: {name}")
                candidates[name] = path.as_posix()
    return candidates


def dependency_windows(lines, candidates):
    """Find which compile layers each object can share with independent work.

    Ninja's DOT output includes order-only edges and intermediate rule nodes.
    Keep both. Each eligible object adds one to the longest chain of compiles.
    It can run in any layer from there up to (but excluding) the first layer
    containing a compile that needs it. All intervals include their left end.
    """
    edges = defaultdict(list)
    degree = Counter()
    objects = {}
    for line in lines:
        if not line.startswith('"'):
            continue
        fields = line.split('"', 4)
        require(len(fields) == 5, f"Unexpected Ninja graph entry: {line[:120]}")
        src, kind, label = fields[1:4]
        if kind == " -> ":
            degree.setdefault(src, 0)
            degree[label] += 1
            edges[src].append(label)
        elif kind == " [label=":
            name = label.replace("\\", "/")
            if name in candidates:
                objects[src] = name
        else:
            raise ValueError(f"Unknown Ninja graph syntax: {line[:120]}")
    require(set(objects.values()) == set(candidates) and objects.keys() <= degree.keys(),
            "Ninja graph did not account for all eligible objects")
    # Topological order, independent of Ninja's traversal order.
    order = [v for v, d in degree.items() if d == 0]
    depth = defaultdict(int)
    for v in order:
        depth[v] += int(v in objects)
        for child in edges.get(v, ()):
            depth[child] = max(depth[child], depth[v])
            degree[child] -= 1
            if degree[child] == 0:
                order.append(child)
    require(len(order) == len(degree), "Cycle in Ninja graph")
    last = max(depth.values(), default=0)
    next_layer = {}
    windows = {}
    for v in reversed(order):
        end = min((next_layer[c] for c in edges.get(v, ())), default=last + 1)
        if v in objects:
            windows[objects[v]] = (depth[v], end)
            next_layer[v] = depth[v]
        else:
            next_layer[v] = end
    return windows


def inspect_graph(final):
    """Read only Ninja manifests. No compiler, checkout, or generated files needed."""
    rules = targets("build.ninja")
    candidates = select(rules, inputs(*final, manifest="build.ninja"))
    require(candidates, "No eligible object edges")
    command = [os.environ.get("NINJA_BIN", "ninja"), "-t", "graph", *final]
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, encoding="utf8") as proc:
        windows = dependency_windows(proc.stdout, candidates)
        require(proc.wait() == 0, "Ninja could not describe the dependency graph")
    # Sweep all possible layers. The last one corresponds to the previous
    # all-prerequisites-first policy. Prefer an earlier start on ties.
    delta = Counter()
    for start, end in windows.values():
        delta[start] += 1
        delta[end] -= 1
    active = best = layer = 0
    for i in sorted(delta):
        active += delta[i]
        if active > best:
            best, layer = active, i
    selected = {n: candidates[n] for n, (start, end) in windows.items() if start <= layer < end}
    before = sum(end <= layer for _, end in windows.values())
    after = len(candidates) - before - len(selected)
    last = max(delta)
    old = sum(end < last for _, end in windows.values())
    note(f"Eligible objects: {len(candidates)}. Old schedule would prepare {old} first. "
         f"Layer {layer}: {before} before workers, {len(selected)} on workers, {after} after.")
    return rules, selected


def freeze_generation():
    """Keep GN from replacing a verified graph on a freshly unpacked VM.

    The archive restores the source and outputs, but external SDK timestamps
    belong to the new host. This graph has already been generated and checked.
    Remove only GN's self-regeneration edges in this private worker or linker.
    All actual build dependencies, including generated headers, remain intact.
    """
    path = Path("build.ninja")
    original = path.read_bytes()
    if b"build build.ninja.stamp: gn" not in original:
        return
    data = original
    for declaration in (b"build build.ninja.stamp: gn", b"build build.ninja: phony build.ninja.stamp"):
        pattern = rb"(?m)^" + re.escape(declaration) + rb"\r?\n(?:[ \t]+[^\n]*\n)*"
        data, count = re.subn(pattern, b"", data)
        require(count == 1, f"Unrecognized GN regeneration edge: {declaration!r}")
    path.write_bytes(data)
    note("Using the prepared GN configuration on this runner.")


def verify_schedule(group, preview, *, restored):
    # The included GN rules use these exact descriptions on both platforms.
    # Count object outputs, not the number of auxiliary commands run by Ninja.
    outputs, auxiliary = [], []
    for line in preview:
        row = re.match(r"^\[\d+/\d+\]\s+(.*)", line)
        if not row:
            continue
        action = row[1]
        obj = re.fullmatch(r"(?:CC|CXX|OBJC|OBJCXX) (.+)", action)
        if obj:
            outputs.append(obj[1].replace("\\", "/"))
        else:
            auxiliary.append(action)
    missing, unexpected = set(group) - set(outputs), set(outputs) - set(group)
    require(not missing and not unexpected and len(outputs) == len(group),
            f"Expected {len(group)} assigned objects, saw {len(outputs)}. "
            f"Missing: {sorted(missing)[:4]}, unexpected: {sorted(unexpected)[:4]}. "
            f"Other actions: {auxiliary[:6]}")
    if auxiliary:
        # Allow incidental local generation after restore, never extra compiles
        # or a new GN configuration. Preparation must be clean before sharing.
        require(restored and all(a.startswith(("ACTION ", "ACTION_FOREACH ", "COPY ",
                                               "STAMP ", "CXX_MODULE ")) for a in auxiliary),
                f"Unexpected work before compilation: {auxiliary[:10]}")
        note(f"Ninja needs {len(auxiliary)} local prerequisite steps: {auxiliary[:6]}")


def check_schedule(group, *, restored=False):
    goal(group)
    preview = ninja("scatter_goal", preview=True)
    verify_schedule(group, preview, restored=restored)


def plan(count, final):
    limit = 5 if os.getenv("PLATFORM") == "macosarm64" else 35
    require(2 <= count <= limit and final, f"Expected 2–{limit} workers and at least one target")
    require(not PLAN.exists(), "Use a fresh output directory")
    rules, candidates = inspect_graph(final)
    require(len(candidates) >= count, f"Found only {len(candidates)} eligible object edges")
    # Only build prerequisites of the selected layer. Later objects keep their
    # original Ninja rules, so their tools are built after the imported objects.
    goal(candidates)
    shared = (inputs("scatter_goal") & rules.keys()) - candidates.keys()
    note(f"Preparing {len(shared)} shared prerequisites for {len(candidates)} objects.")
    if shared:
        goal(shared)
        preview = ninja("scatter_goal", preview=True)
        steps = sum(bool(re.match(r"^\[\d+/\d+\]", line)) for line in preview)
        note(f"Ninja dry run: {steps} preparation steps before {len(candidates)} parallel objects.")
        ninja("scatter_goal")
    # Some objects were needed to bootstrap tools. Leave them in the seed.
    pending = {n: f for n, f in candidates.items() if not Path(n).is_file()}
    require(len(pending) >= count, "Too few independent objects after preparation")
    # Interleave neighboring files in each library to spread expensive targets.
    names = sorted(pending)
    groups = [names[i::count] for i in range(count)]
    # A missing shared prerequisite should fail before any VM downloads the tree.
    check_schedule(names)
    goal([])
    PLAN.write_text(json.dumps({
        "run": os.getenv("GITHUB_RUN_ID"), "revision": os.getenv("GITHUB_SHA"),
        "platform": os.getenv("PLATFORM"), "targets": final, "groups": groups,
        "snapshot": os.getenv("SCATTER_KEY") or None,
        "files": {f: digest(Path(f)) for f in sorted(set(pending.values()))},
    }, sort_keys=True), encoding="utf8")
    note(f"Planned {len(pending)} objects in {count} groups: {[len(g) for g in groups]}")


def read_plan():
    p = json.loads(PLAN.read_text(encoding="utf8"))
    identity = {"run": os.getenv("SEED_RUN_ID") or os.getenv("GITHUB_RUN_ID"),
                "revision": os.getenv("SEED_SHA") or os.getenv("GITHUB_SHA"),
                "platform": os.getenv("PLATFORM"), "snapshot": os.getenv("SCATTER_KEY") or None}
    for key, value in identity.items():
        require(p[key] == value, f"Wrong {key} for this build")
    if os.getenv("COUNT"):
        require(len(p["groups"]) == int(os.environ["COUNT"]), "Wrong worker count")
    names = [n for group in p["groups"] for n in group]
    require(all(OBJECT.fullmatch(n) and ".." not in n.split("/") for n in names),
            "Unsafe object path")
    require(len(set(names)) == len(names) and all(p["groups"]), "Invalid object ownership")
    for name, checksum in p["files"].items():
        require(digest(Path(name)) == checksum, f"Changed build definition: {name}")
    return p


ACTION_UNITS = {
    "cef/libcef/browser/chrome/chrome_browser_host_impl.cc":
        "obj/cef/libcef_static/chrome_browser_host_impl.obj",
    "chrome/browser/ui/extensions/extension_install_ui_desktop.cc":
        "obj/chrome/browser/ui/extensions/impl/extension_install_ui_desktop.obj",
}


def patch_actions(patch):
    """Apply only the two Windows sources outside the prepared object set."""
    p = read_plan()
    require(p["platform"] == "windows64", "Unexpected action patch platform")
    root = Path.cwd().parent.parent
    command = ["git", "-C", str(root), "-c", "core.autocrlf=false", "apply", "--whitespace=error"]
    stats = subprocess.check_output(command + ["--numstat", "-z", str(patch)]).decode()
    paths = [entry.split("\t", 2)[2] for entry in stats.split("\0") if entry]
    require(sorted(paths) == sorted(ACTION_UNITS), "Unexpected action patch inputs")
    for source, obj in ACTION_UNITS.items():
        output = Path(obj)
        manifest = output.parent.with_suffix(".ninja")
        require(not output.exists() and
                f"build {obj}: cxx ../../{source} " in manifest.read_text(encoding="utf8"),
                f"Action source is missing or already compiled: {source}")
    # The authenticated pre-v2 Windows snapshot already includes this patch.
    if p["revision"] == "0c592d3905ad2c67a26298c96b4c63b38db8de2d":
        subprocess.run(command + ["--reverse", "--check", str(patch)], check=True)
    else:
        subprocess.run(command + ["--check", str(patch)], check=True)
        subprocess.run(command + [str(patch)], check=True)
    # Bind the worker outputs to the patched source bytes as well as the
    # immutable original plan. A different edit cannot be linked by mistake.
    p["action_sources"] = {source: digest(root / source) for source in paths}
    PLAN.write_text(json.dumps(p, sort_keys=True), encoding="utf8")


def worker(index, dest):
    p = read_plan()
    require(0 <= index < len(p["groups"]), "Invalid worker number")
    if os.getenv("SIZE") == "cef" and p["platform"] == "windows64":
        require(p.get("action_sources"), "Missing Windows action patch")
    group = p["groups"][index]
    freeze_generation()
    check_schedule(group, restored=True)
    note(f"Worker {index} verified all {len(group)} assigned outputs. Starting compilation.")
    start = time.monotonic()
    ninja("scatter_goal")
    duration = round(time.monotonic() - start, 2)
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / f"part-{index}.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as z:
        for name in group:
            file = Path(name)
            require(file.is_file() and not file.is_symlink() and file.stat().st_size,
                    f"Missing output: {name}")
            z.write(file, name)
        z.comment = digest(PLAN).encode()
    archive.with_suffix(".sha256").write_text(digest(archive), encoding="ascii")
    note(f"Worker {index}: {len(group)} objects in {duration}s. {archive.stat().st_size:,} bytes.")


def collect(p, src, local=None):
    require(local is None or 0 <= local < len(p["groups"]), "Invalid local worker")
    files = list(src.glob("part-*.zip"))
    require(len(files) == len(p["groups"]), "Missing or extra worker archives")
    plan_hash = digest(PLAN).encode()
    for i, group in enumerate(p["groups"]):
        archive = src / f"part-{i}.zip"
        require(digest(archive) == archive.with_suffix(".sha256").read_text().strip(),
                f"Bad SHA-256 for {archive}")
        with zipfile.ZipFile(archive) as z:
            require(z.comment == plan_hash, "Objects from a different seed")
            require(z.namelist() == group, f"Unexpected, duplicate or missing objects in part {i}")
            for name in group:
                path = Path(name)
                require(path.resolve().is_relative_to(Path.cwd().resolve()), "Escaping output path")
                if i == local:
                    with z.open(name) as source:
                        require(not path.is_symlink() and path.is_file() and path.stat().st_size and
                                digest(path) == hashlib.file_digest(source, "sha256").hexdigest(),
                                f"Changed local object: {name}")
                    continue
                path.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output, length=1024*1024)
                    require(output.tell() > 0, f"Empty object {name}")
        # Free temporary space on the disposable linker while importing.
        archive.unlink()


def link(src, local=None):
    p = read_plan()
    freeze_generation()
    collect(p, src, local)
    imported = {name for group in p["groups"] for name in group}
    remaining = imported.copy()
    # Treat verified outputs as source inputs to the remaining Ninja edges.
    # This only affects the disposable linker's generated .ninja files.
    for filename in p["files"]:
        path = Path(filename)
        data = path.read_bytes()
        chunks, prev = [], 0
        for name, _, start, end in compile_stanzas(data):
            if name in remaining:
                chunks.append(data[prev:start])
                prev = end
                remaining.remove(name)
        chunks.append(data[prev:])
        path.write_bytes(b"".join(chunks))
    require(not remaining, f"Unmatched objects: {len(remaining)}")
    goal([])
    require(not (targets().keys() & imported), "Imported objects still have producers")
    require(imported <= inputs(*p["targets"]), "Final graph lost worker outputs")
    note(f"Verified and imported {len(imported)} objects. Linking {p['targets']}.")
    ninja(*p["targets"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    report = commands.add_parser("inspect", help="Show the split without executing the build")
    report.add_argument("targets", nargs="+")
    bundle = commands.add_parser("snapshot", help="Save generated Ninja files for offline tests")
    bundle.add_argument("dest", type=Path)
    commands.add_parser("patch-actions").add_argument("patch", type=Path)
    seed = commands.add_parser("plan")
    seed.add_argument("count", type=int)
    seed.add_argument("targets", nargs="+")
    shard = commands.add_parser("worker")
    shard.add_argument("index", type=int)
    shard.add_argument("dest", type=Path)
    finish = commands.add_parser("link")
    finish.add_argument("src", type=Path)
    finish.add_argument("--local", type=int)
    args = parser.parse_args()
    if args.operation == "snapshot":
        snapshot(args.dest)
    elif args.operation == "patch-actions":
        patch_actions(args.patch.resolve())
    elif args.operation == "inspect":
        inspect_graph(args.targets)
    elif args.operation == "plan":
        plan(args.count, args.targets)
    elif args.operation == "worker":
        worker(args.index, args.dest)
    else:
        link(args.src, args.local)
