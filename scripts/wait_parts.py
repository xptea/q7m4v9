"""Coordinate only sibling uploads in the same authenticated Actions run."""
import os
import time


def outstanding(get, run, platform, size, count):
    # The current workflow produces fewer than 100 artifacts, including smoke
    # tests, both platforms and snapshots. Paginate for retries and additions.
    need = {f"objects-{size}-{platform}-{i}" for i in range(1, count)}
    page = 1
    while need:
        items = get(f"runs/{run}/artifacts?per_page=100&page={page}")["artifacts"]
        for item in items:
            if not item["expired"] and item["size_in_bytes"] > 0:
                need.discard(item["name"])
        if len(items) < 100:
            break
        page += 1
    return need


def wait(get, run, platform, size, count):
    delay, limit = (25, 5400) if size == "cef" else (4, 360)
    end = time.monotonic() + limit
    failures = 0
    while time.monotonic() < end:
        try:
            missing = outstanding(get, run, platform, size, count)
            if not missing:
                print(f"All {count - 1} sibling uploads ready on {platform}.")
                return
            print(f"Waiting for {len(missing)} partitions on {platform}.", flush=True)
            jobs = get(f"runs/{run}/jobs?filter=latest&per_page=100")["jobs"]
            for job in jobs:
                if job["conclusion"] in ("failure", "timed_out", "cancelled", "startup_failure"):
                    for name in missing:
                        part = name.rsplit("-", 1)[1]
                        if job["name"].endswith(f"Compile part {part} on {platform}"):
                            raise RuntimeError(f"Missing upload from failed job {job['name']}")
            failures = 0
        except OSError:
            failures += 1
            if failures >= 4:
                raise
        time.sleep(delay)
    raise TimeoutError(f"Worker uploads on {platform} did not finish within {limit}s")


if __name__ == "__main__":
    from seed_lookup import request
    wait(request, int(os.environ["GITHUB_RUN_ID"]), os.environ["PLATFORM"],
         os.environ["SIZE"], int(os.environ["COUNT"]))
