"""Find a compatible completed preparation in this repository's Actions artifacts."""
import datetime as dt
import hashlib
import json
import os
import re
from pathlib import Path
import urllib.request


BRANCH = "experimental/distributed-cef"
WORKFLOW = ".github/workflows/experiment.yml"


def identity(root=None):
    # Version the prepared-tree format independently of scheduling, smoke
    # tests, packaging and action patches applied *after* restoration.
    root = root or Path(__file__).resolve().parent.parent
    platform = os.environ["PLATFORM"]
    family = {"windows64": "windows", "macosarm64": "macos"}[platform]
    files = [root / name for name in (
        "CEF_COMMIT", "CEF_VERSION", "platforms.json",
        "scripts/cef-build.sh", "scripts/scatter.sh", "scripts/privacy.py",
        "scripts/source-times.py", f"scripts/lib/{family}.sh", f"scripts/platforms/{platform}.sh",
    )]
    files.extend((root / "privacy").rglob("*"))
    files.extend(p for p in (root / "scripts").rglob("*.patch")
                 if p != root / "scripts/void-actions.patch")
    config = [os.environ.get(k, "") for k in (
        "PLATFORM", "COUNT", "CEF_PGO", "GN_DEFINES_EXTRA", "XCODE_VERSION",
        "ImageOS", "ImageVersion", "RUNNER_ARCH", "RUNNER_OS",
    )]
    key = hashlib.sha256(b"scatter-seed-v2\0" + json.dumps(config).encode())
    for path in sorted(p for p in files if p.is_file()):
        key.update(path.relative_to(root).as_posix().encode() + b"\0")
        key.update(hashlib.sha256(path.read_bytes()).digest())
    return f"seed-cef-{config[0]}-{key.hexdigest()}"


def repo_request(path):
    url = "https://api.github.com/repos/" + os.environ["GITHUB_REPOSITORY"] + "/" + path
    req = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"],
        "Accept": "application/vnd.github+json",
    })
    with urllib.request.urlopen(req, timeout=12) as response:
        return json.load(response)


def request(path):
    return repo_request("actions/" + path)


def pinned(subject, get=request, compare=repo_request):
    """Resume a specific immutable artifact across scheduling-only changes.

    A platform's upload can be complete while another platform is still
    running. Refuse to fall back to a fresh checkout on any lookup failure.
    """
    platform = os.environ["PLATFORM"]
    match = re.fullmatch(r"\[cef-resume\] (windows64|macosarm64) (\d+) (\d+) ([a-f0-9]{64})", subject)
    if not match or match[1] != platform or os.environ["GITHUB_REF"] != "refs/heads/" + BRANCH:
        raise ValueError("Expected [cef-resume] <platform> <run ID> <artifact ID> <sha256>")
    source, artifact = int(match[2]), int(match[3])
    item = get(f"artifacts/{artifact}")
    run = get(f"runs/{source}")
    repo = int(os.environ["GITHUB_REPOSITORY_ID"])
    meta = item["workflow_run"]
    cutoff = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=14)
    if not (item["id"] == artifact and item["digest"] == "sha256:" + match[4]
            and re.fullmatch(f"seed-cef-{platform}-[a-f0-9]{{64}}", item["name"])
            and not item["expired"] and dt.datetime.fromisoformat(item["expires_at"]) >= cutoff
            and run["id"] == meta["id"] == source and run["path"] == WORKFLOW
            and run["head_branch"] == meta["head_branch"] == BRANCH
            and run["event"] in ("push", "workflow_dispatch")
            and run["head_repository"]["id"] == meta["head_repository_id"] == meta["repository_id"] == repo
            and run["head_sha"] == meta["head_sha"] and re.fullmatch("[a-f0-9]{40}", run["head_sha"])):
        raise ValueError("Untrusted, stale or mismatched snapshot")
    changes = compare(f"compare/{run['head_sha']}...{os.environ['GITHUB_SHA']}")
    allowed = {WORKFLOW, ".github/workflows/scatter-platform.yml", "scripts/seed_lookup.py",
               "scripts/scatter.py", "scripts/scatter_fixture.py", "scripts/test_scatter.py", "README.md"}
    if (changes["status"] not in ("ahead", "identical") or len(changes["files"]) >= 300 or
            any(f["filename"] not in allowed or f["status"] != "modified" for f in changes["files"])):
        raise ValueError("Only scheduling or test changes may reuse a pinned build tree")
    print(f"Verified artifact {artifact} from {source} for {platform}.")
    return item["name"], (source, run["head_sha"])


def find(name, get=request, *, expected_digest=None):
    if os.environ["GITHUB_REF"] != "refs/heads/" + BRANCH:
        return None
    repo = int(os.environ["GITHUB_REPOSITORY_ID"])
    # Link now shares the 355 minute worker timeout. Allow queueing time too.
    cutoff = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=8)
    for item in get(f"artifacts?name={name}&per_page=10")["artifacts"]:
        if expected_digest and item.get("digest") != expected_digest:
            continue
        if (item["name"] != name or item["expired"] or
                dt.datetime.fromisoformat(item["expires_at"]) < cutoff):
            continue
        meta = item.get("workflow_run") or {}
        if (meta.get("head_branch") != BRANCH or meta.get("head_repository_id") != repo
                or meta.get("repository_id") != repo or str(meta.get("id")) == os.environ["GITHUB_RUN_ID"]):
            continue
        run = get(f"runs/{int(meta['id'])}")
        # Never restore a pull request's tree, a different workflow's tree,
        # or one from another repository (even when the branch names match).
        if (run["id"] == meta["id"] and run["status"] == "completed"
                and run["path"] == WORKFLOW and run["event"] in ("push", "workflow_dispatch")
                and run["head_branch"] == BRANCH and run["head_repository"]["id"] == repo
                and run["head_sha"] == meta["head_sha"] and re.fullmatch("[a-f0-9]{40}", run["head_sha"])):
            return run["id"], run["head_sha"]
    return None


def compatible(name, get=request):
    current = find(name, get)
    if current:
        return name, current
    # One-time migration from the two audited 156 snapshots. Keys on the
    # left pin the complete new recipe AND image. Never alias a later pin,
    # modified SDK, different runner or arbitrary old run. These expire Dec 21.
    legacy = {
        "seed-cef-windows64-3329164ef87ac2adaaf320ac42a5d002786f9cc13e7fa7bdc8d6ffe1542582d5": (
            "seed-cef-windows64-9ad8dd770771bfdcb575a7a2e87817d745a4d8134196637b47bf35fbe01d0cea",
            "sha256:1e6f0455f1470fb6604a6205dcc8386cea1cd5bde67e4bb84fd01ea8d398cfba",
            50435575088, "0c592d3905ad2c67a26298c96b4c63b38db8de2d"),
        "seed-cef-macosarm64-c5b99d9836c4a1ae7f62cbd2f0aa16a5d60ee8031a269e1c8ba7e314e413a5fb": (
            "seed-cef-macosarm64-3e27c32056b2988046d68648107b0c79de5843303ea5ab048ed4eafb8cc496f6",
            "sha256:e4afc785c8a3b04da2af5d9d9bfb938001a2145b2a7d70104652ce999b8e7ba7",
            50193737521, "4607e5fe8c77f39f2da52b8a9ee74aaa70c80f94"),
    }
    if name in legacy:
        old, checksum, run, revision = legacy[name]
        if run == 50435575088 and hashlib.sha256(
                Path(__file__).with_name("void-actions.patch").read_bytes()).hexdigest() != (
                "cb90631ef8b3599c48bdbfceee2141a31db10de37b8e3a50777a2404935bbfbc"):
            return name, None
        if find(old, get, expected_digest=checksum) == (run, revision):
            return old, (run, revision)
    return name, None


def main():
    name = identity()
    result = None
    if os.environ.get("RESUME_ONLY") == "true":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf8"))
        name, result = pinned(event["head_commit"]["message"].splitlines()[0], request, repo_request)
    elif os.environ.get("ImageVersion") and os.environ.get("FORCE_CLEAN") != "true":
        try:
            name, result = compatible(name)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"::warning::Could not check for an existing snapshot ({type(error).__name__}).")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf8") as out:
        print(f"name={name}", file=out)
        if result:
            run, sha = result
            print(f"run={run}\nsha={sha}", file=out)
            print("shards=" + json.dumps(list(range(int(os.environ["COUNT"])))), file=out)
            print(f"Reusing prepared tree from run {run}. No new Chromium checkout.")
        else:
            print("Preparing a fresh CEF checkout.")


if __name__ == "__main__":
    main()
