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


def identity():
    # Hash the files as checked out, including any platform-specific line endings.
    root = Path(__file__).resolve().parent.parent
    files = [root / name for name in (
        "CEF_COMMIT", "CEF_VERSION", "platforms.json", WORKFLOW, ".github/workflows/scatter-platform.yml",
    )]
    files.extend((root / "privacy").rglob("*"))
    for suffix in ("*.py", "*.sh", "*.patch"):
        files.extend((root / "scripts").rglob(suffix))
    config = [os.environ.get(k, "") for k in (
        "PLATFORM", "COUNT", "CEF_PGO", "GN_DEFINES_EXTRA", "XCODE_VERSION",
        "ImageOS", "ImageVersion", "RUNNER_ARCH", "RUNNER_OS",
    )]
    key = hashlib.sha256(json.dumps(config).encode())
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


def find(name, get=request):
    if os.environ["GITHUB_REF"] != "refs/heads/" + BRANCH:
        return None
    repo = int(os.environ["GITHUB_REPOSITORY_ID"])
    # Leave room for a full worker timeout, linking and retries.
    cutoff = dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=14)
    for item in get(f"artifacts?name={name}&per_page=10")["artifacts"]:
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


def main():
    name = identity()
    result = None
    if os.environ.get("RESUME_ONLY") == "true":
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf8"))
        name, result = pinned(event["head_commit"]["message"].splitlines()[0], request, repo_request)
    elif os.environ.get("ImageVersion") and os.environ.get("FORCE_CLEAN") != "true":
        try:
            result = find(name)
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
