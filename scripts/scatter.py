"""Split one frozen Ninja graph. Run in a fresh disposable output directory.

Only simple, single-output C-family compile edges may be exported. The linker
uses the seed's original graph with those edges removed in its private copy.
No worker's incremental state is imported or published to the baseline.
"""
import argparse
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


def ninja(*args, query=False, preview=False):
    command = [os.environ.get("NINJA_BIN", "ninja"), "-f", str(GRAPH)]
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


def targets():
    return {name: rule for line in ninja("-t", "targets", "all", query=True)
            for name, sep, rule in [line.rpartition(": ")] if sep}


def inputs(*names):
    # Chromium 156 ships Ninja 1.12, which has no -E option. Undo the
    # shell quoting of names that include spaces before matching targets.
    def normalize(name):
        if name.startswith("'") and name.endswith("'"):
            name = name[1:-1].replace("'\\''", "'")
        elif name.startswith('"') and name.endswith('"'):
            name = name[1:-1]
        return name.replace("\\", "/")
    return {normalize(n) for n in ninja("-t", "inputs", *names, query=True)}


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


def select(rules, needed):
    candidates = {}
    for path in manifests():
        for name, rule, _, _ in compile_stanzas(path.read_bytes()):
            if name in needed and RULE.fullmatch(rule) and rules.get(name) == rule:
                require(name not in candidates, f"Duplicate compile edge: {name}")
                candidates[name] = path.as_posix()
    return candidates


def check_schedule(group):
    goal(group)
    preview = ninja("scatter_goal", preview=True)
    actions = sum(bool(re.match(r"^\[\d+/\d+\]", line)) for line in preview)
    require(actions == len(group), f"Expected {len(group)} compile steps, got {actions}. "
            f"Check shared dependencies and timestamps. First steps: {preview[:4]}")


def plan(count, final):
    limit = 5 if os.getenv("PLATFORM") == "macosarm64" else 35
    require(2 <= count <= limit and final, f"Expected 2–{limit} workers and at least one target")
    require(not PLAN.exists(), "Use a fresh output directory")
    goal([])
    rules = targets()
    candidates = select(rules, inputs(*final))
    require(len(candidates) >= count, f"Found only {len(candidates)} eligible object edges")
    # Evaluate exactly the generated inputs of the object closure, including
    # order-only headers, code generators and any tools needed to run them.
    goal(candidates)
    shared = (inputs("scatter_goal") & rules.keys()) - candidates.keys()
    note(f"Preparing {len(shared)} shared prerequisites for {len(candidates)} objects.")
    if shared:
        goal(shared)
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
        "files": {f: digest(Path(f)) for f in sorted(set(pending.values()))},
    }, sort_keys=True), encoding="utf8")
    note(f"Planned {len(pending)} objects in {count} groups: {[len(g) for g in groups]}")


def read_plan():
    p = json.loads(PLAN.read_text(encoding="utf8"))
    for key, variable in [("run", "GITHUB_RUN_ID"), ("revision", "GITHUB_SHA"), ("platform", "PLATFORM")]:
        require(p[key] == os.getenv(variable), f"Wrong {key} for this build")
    names = [n for group in p["groups"] for n in group]
    require(all(OBJECT.fullmatch(n) and ".." not in n.split("/") for n in names),
            "Unsafe object path")
    require(len(set(names)) == len(names) and all(p["groups"]), "Invalid object ownership")
    for name, checksum in p["files"].items():
        require(digest(Path(name)) == checksum, f"Changed build definition: {name}")
    return p


def worker(index, dest):
    p = read_plan()
    require(0 <= index < len(p["groups"]), "Invalid worker number")
    group = p["groups"][index]
    check_schedule(group)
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


def collect(p, src):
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
                path.parent.mkdir(parents=True, exist_ok=True)
                with z.open(name) as source, path.open("xb") as output:
                    shutil.copyfileobj(source, output, length=1024*1024)
                    require(output.tell() > 0, f"Empty object {name}")
        # Free temporary space on the disposable linker while importing.
        archive.unlink()


def link(src):
    p = read_plan()
    collect(p, src)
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
    seed = commands.add_parser("plan")
    seed.add_argument("count", type=int)
    seed.add_argument("targets", nargs="+")
    shard = commands.add_parser("worker")
    shard.add_argument("index", type=int)
    shard.add_argument("dest", type=Path)
    commands.add_parser("link").add_argument("src", type=Path)
    args = parser.parse_args()
    if args.operation == "plan":
        plan(args.count, args.targets)
    elif args.operation == "worker":
        worker(args.index, args.dest)
    else:
        link(args.src)
