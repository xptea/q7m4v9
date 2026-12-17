"""Check the privacy patch set against just the affected upstream files, or apply it."""
import argparse
import base64
import concurrent.futures
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
LOCK = ROOT / "privacy/upstream.json"
RAW = "https://raw.githubusercontent.com"


def fetch(url):
    for delay in (0, 1, 3):
        time.sleep(delay)
        try:
            with urllib.request.urlopen(url, timeout=35) as response:
                return response.read()
        except OSError as exc:
            print(f"Could not fetch {url}: {exc}", flush=True)
            if delay == 3:
                raise


def source(version, path):
    try:
        return fetch(f"{RAW}/chromium/chromium/{version}/{path}")
    except OSError:
        url = f"https://chromium.googlesource.com/chromium/src/+/refs/tags/{version}/{path}?format=TEXT"
        return base64.b64decode(fetch(url))


def validate(lock, version):
    if not re.fullmatch(r"\d+\.0\.\d+\.\d+", version):
        raise ValueError("Invalid Chromium version")
    if not lock["version"].startswith(version.rsplit(".", 1)[0] + "."):
        raise ValueError("Review the ungoogled-chromium patches before changing branches")
    if not re.fullmatch("[0-9a-f]{40}", lock["ref"]) or not lock["patches"]:
        raise ValueError("Expected pinned upstream with required patches")


def patch_data(lock, name):
    data = fetch(f"{RAW}/ungoogled-software/ungoogled-chromium/{lock['ref']}/{name}")
    if hashlib.sha256(data).hexdigest() != lock["patches"][name]:
        raise ValueError(f"SHA-256 mismatch for {name}")
    return data


def targets(data):
    paths = re.findall(rb"^\+\+\+ b/([^\r\n\t]+)", data, re.M)
    old = re.findall(rb"^--- a/([^\r\n\t]+)", data, re.M)
    if not paths or paths != old:
        raise ValueError("Only in-place source patches supported")
    for path in paths:
        if not re.fullmatch(rb"[\w.-]+(?:/[\w.-]+)*", path) or b".." in path.split(b"/"):
            raise ValueError("Unsafe patch path")
        yield path.decode("ascii")


def apply(src, files, verify=False):
    command = ["git", "apply", "--whitespace=nowarn"]
    if verify:
        command.append("--reverse")
    subprocess.run(command + ["--check"] + files, cwd=src, check=True)
    if not verify:
        subprocess.run(command + files, cwd=src, check=True)
        apply(src, files, verify=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["check", "apply", "verify"])
    parser.add_argument("--src", type=Path)
    parser.add_argument("--version", default=(ROOT / "CEF_VERSION").read_text().strip().split("chromium-")[-1])
    args = parser.parse_args()
    lock = json.loads(LOCK.read_text())
    validate(lock, args.version)
    if (args.mode == "check") != (args.src is None):
        parser.error("--src is required only for apply and verify")
    with tempfile.TemporaryDirectory() as temp, concurrent.futures.ThreadPoolExecutor(4) as pool:
        tmp = Path(temp)
        paths, files = set(), []
        names = lock["patches"]
        for name, data in zip(names, pool.map(lambda name: patch_data(lock, name), names)):
            patch = tmp / Path(name).name
            patch.write_bytes(data)
            files.append(str(patch))
            paths.update(targets(data))
            print(f"Verified {patch.name}", flush=True)
        src = args.src
        if args.mode == "check":
            src = tmp / "src"
            def download(path):
                file = src / path
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(source(args.version, path))
            list(pool.map(download, paths))
            subprocess.run(["git", "init", "-q"], cwd=src, check=True)
        else:
            version = dict(line.split("=", 1) for line in (src / "chrome/VERSION").read_text().splitlines() if "=" in line)
            if ".".join(version[k] for k in ("MAJOR", "MINOR", "BUILD", "PATCH")) != args.version:
                raise ValueError("Unexpected Chromium checkout")
        apply(src, files, args.mode == "verify")
        print(f"{args.mode}: {len(files)} patches, {len(paths)} files, Chromium {args.version}")


if __name__ == "__main__":
    main()
