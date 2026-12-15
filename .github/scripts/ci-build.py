#!/usr/bin/env python3
# Hands builds to later jobs, the deployer and the release broker as assets of the draft ci-builds release, which, unlike artifacts, use no Actions storage.
# Usage: ci-build.py upload <name> [--optional] <path>... | ci-build.py download <asset id | name | name pattern> <folder>
# A download by name or pattern needs `actions: read` as well, to read this run's logs.

import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

TAG = "ci-builds"
REPO = os.environ["GITHUB_REPOSITORY"]
TOKEN = os.environ["GITHUB_TOKEN"]
ASSET_NAME = re.compile(r"[0-9]+-[0-9]+-[a-z0-9-]+\.tar")


def call(method, url, body=None, headers=None):
    sent = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        **(headers or {}),
    }
    request = urllib.request.Request(url, data=body, method=method, headers=sent)
    # urllib does not pass this header on when it follows a redirect, so a signed download link never gets the token.
    request.add_unredirected_header("Authorization", f"Bearer {TOKEN}")
    opener = urllib.request.build_opener()
    # Only reads are retried: a retried upload could leave a half-written asset of the same name.
    for delay in (5, 15, 45) if method == "GET" else ():
        try:
            return opener.open(request, timeout=600)
        except urllib.error.HTTPError as error:
            if error.code not in (429, 500, 502, 503, 504):
                raise
            print(
                f"retrying {method} {url.split('?')[0]} in {delay}s: {error.code}",
                file=sys.stderr,
            )
        except OSError as error:
            # Without the query, as a signed download link must not reach the log.
            print(
                f"retrying {method} {url.split('?')[0]} in {delay}s: {error}",
                file=sys.stderr,
            )
        time.sleep(delay)
    return opener.open(request, timeout=600)


def delete(path):
    try:
        api("DELETE", path)
    except urllib.error.HTTPError as error:
        # Another job's prune removed it first.
        if error.code != 404:
            raise


def created(item):
    return datetime.fromisoformat(item["created_at"].replace("Z", "+00:00"))


def api(method, path, payload=None):
    body = None if payload is None else json.dumps(payload).encode()
    with call(
        method,
        f"https://api.github.com{path}",
        body,
        {"Content-Type": "application/json"},
    ) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def drafts():
    found = []
    for page in range(1, 100):
        batch = api("GET", f"/repos/{REPO}/releases?per_page=100&page={page}")
        found += [
            r
            for r in batch
            if r["draft"]
            and r["name"] == TAG
            and r["author"]["login"] == "github-actions[bot]"
        ]
        if len(batch) < 100:
            return sorted(found, key=lambda r: r["id"])
    sys.exit(f"{REPO} has too many releases to find the {TAG} draft")


def release():
    # A draft is listed only to tokens that can push, and keeps the builds of a public repository private.
    found = drafts()
    if found:
        return found[0]
    made = api(
        "POST",
        f"/repos/{REPO}/releases",
        {
            "tag_name": TAG,
            "name": TAG,
            "draft": True,
            "prerelease": True,
            "body": "Builds CI hands to its later jobs, the deployer and the release broker; each upload removes those over seven days old.",
        },
    )
    # The list shows a new release only after a few seconds.
    for delay in (1, 2, 4, 8, 16, 32):
        found = drafts()
        if any(r["id"] == made["id"] for r in found):
            break
        time.sleep(delay)
    else:
        sys.exit(f"the new {TAG} draft {made['id']} never appeared in the release list")
    # Jobs that started at once may each have made one; each uses the oldest it sees, and prune removes the rest once empty.
    return found[0]


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as file:
        for chunk in iter(lambda: file.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def upload(name, paths, optional):
    if not re.fullmatch(r"[a-z0-9-]+", name):
        sys.exit(f"unsafe build name {name}")
    if not paths and not optional:
        sys.exit(f"{name}: no files given, as a glob matched nothing")
    found = [path for path in paths if os.path.exists(path)]
    missing = sorted(set(paths) - set(found))
    if missing and not optional:
        sys.exit(f"missing {', '.join(missing)}")
    for path in missing:
        print(f"::warning::{name}: no {path}")
    if not found:
        return
    asset = (
        f"{os.environ['GITHUB_RUN_ID']}-{os.environ['GITHUB_RUN_ATTEMPT']}-{name}.tar"
    )
    archive = os.path.join(os.environ["RUNNER_TEMP"], asset)
    with tarfile.open(archive, "w") as tar:
        for path in found:
            tar.add(path, arcname=os.path.basename(path.rstrip("/\\")))
    digest = sha256(archive)
    target = release()
    query = urllib.parse.urlencode({"name": asset})
    for delay in (5, 15, 45, 0):
        try:
            with open(archive, "rb") as file:
                response = call(
                    "POST",
                    f"https://uploads.github.com/repos/{REPO}/releases/{target['id']}/assets?{query}",
                    file,
                    {
                        "Content-Type": "application/x-tar",
                        "Content-Length": str(os.path.getsize(archive)),
                    },
                )
            break
        except OSError as error:
            if not delay or (
                isinstance(error, urllib.error.HTTPError)
                and error.code not in (500, 502, 503, 504)
            ):
                raise
            print(
                f"retrying the upload of {asset} in {delay}s: {error}", file=sys.stderr
            )
            time.sleep(delay)
            # A dropped upload can leave a half-written asset of this name, which would refuse the next try.
            for old in assets_of(target["id"]):
                if old["name"] == asset:
                    delete(f"/repos/{REPO}/releases/assets/{old['id']}")
    with response:
        uploaded = json.loads(response.read())
    os.remove(archive)
    if uploaded["name"] != asset or uploaded.get("digest") != f"sha256:{digest}":
        sys.exit(
            f"GitHub stored {uploaded['name']} as {uploaded.get('digest')}, not sha256:{digest}"
        )
    # The deployer and the release broker (small_marvel_ci_cd) accept the asset only if the run's log has this line.
    print(f"ci-build {asset} {uploaded['id']} sha256:{digest}")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a") as output:
            output.write(f"asset={uploaded['id']}\n")
    prune()


def assets_of(release_id):
    found = []
    for page in range(1, 100):
        batch = api(
            "GET",
            f"/repos/{REPO}/releases/{release_id}/assets?per_page=100&page={page}",
        )
        found += batch
        if len(batch) < 100:
            break
    return found


def prune():
    now = datetime.now(timezone.utc)
    found = drafts()
    for draft in found:
        assets = assets_of(draft["id"])
        old = [asset for asset in assets if created(asset) < now - timedelta(days=7)]
        for asset in old:
            delete(f"/repos/{REPO}/releases/assets/{asset['id']}")
            print(f"removed {asset['name']}, uploaded {asset['created_at']}")
        # A second draft from a creation race goes once it is empty and a day old, when no job still uploads to it.
        if (
            draft is not found[0]
            and len(old) == len(assets)
            and created(draft) < now - timedelta(days=1)
        ):
            delete(f"/repos/{REPO}/releases/{draft['id']}")
            print(f"removed the extra {TAG} draft {draft['id']}")


def logged_builds():
    # Each upload line this run's finished jobs printed: another workflow can add or swap assets on the draft, but cannot write this run's logs.
    run = os.environ["GITHUB_RUN_ID"]
    line = re.compile(
        rf"ci-build ({run}-([0-9]+)-([a-z0-9-]+)\.tar) ([0-9]+) sha256:([0-9a-f]{{64}})$"
    )
    found = []
    unread = 0
    for page in range(1, 100):
        jobs = api(
            "GET",
            f"/repos/{REPO}/actions/runs/{run}/jobs?filter=all&per_page=100&page={page}",
        )["jobs"]
        for job in jobs:
            # Only a job that succeeded is needed by a later one; jobs that never started have no log at all.
            if job["conclusion"] != "success":
                continue
            try:
                response = call(
                    "GET",
                    f"https://api.github.com/repos/{REPO}/actions/jobs/{job['id']}/logs",
                )
            except urllib.error.HTTPError as error:
                if error.code != 404:
                    raise
                unread += 1
                continue
            with response:
                for entry in response:
                    if match := line.search(entry.decode(errors="replace").rstrip()):
                        found.append((int(match[2]), match[3], int(match[4]), match[5]))
        if len(jobs) < 100:
            return found, unread
    sys.exit("this run has too many jobs to read")


def assets_of_run(pattern):
    # Per matching name, the newest upload by this run, as a re-run of only its failed jobs keeps the builds of earlier attempts.
    # A job's log is published a little after the job ends, so all finished jobs' logs must be readable first.
    for delay in (5, 10, 20, 40, 80, 0):
        found, unread = logged_builds()
        newest = {}
        for attempt, name, asset_id, digest in found:
            if fnmatch.fnmatchcase(name, pattern):
                newest[name] = max(
                    newest.get(name, (0, 0, "")), (attempt, asset_id, digest)
                )
        if newest and not unread:
            break
        time.sleep(delay)
    else:
        sys.exit(
            f"{unread} finished jobs of this run have no log yet"
            if unread
            else f"no finished job of this run uploaded anything named {pattern}"
        )
    return [(asset_id, digest) for _, asset_id, digest in newest.values()]


def download_one(asset_id, folder, digest=None):
    meta = api("GET", f"/repos/{REPO}/releases/assets/{asset_id}")
    if not ASSET_NAME.fullmatch(meta["name"]):
        sys.exit(f"asset {asset_id} is {meta['name']}, not a CI build")
    if digest and meta["digest"] != f"sha256:{digest}":
        sys.exit(
            f"{meta['name']} is {meta['digest']} on GitHub, not the sha256:{digest} its upload logged"
        )
    archive = os.path.join(os.environ["RUNNER_TEMP"], meta["name"])
    response = call("GET", meta["url"], headers={"Accept": "application/octet-stream"})
    with response, open(archive, "wb") as file:
        file.writelines(iter(lambda: response.read(1 << 20), b""))
    if f"sha256:{sha256(archive)}" != meta["digest"]:
        sys.exit(f"{meta['name']} does not hash to GitHub's {meta['digest']}")
    os.makedirs(folder, exist_ok=True)
    subprocess.run(["tar", "-xf", archive, "-C", folder], check=True)
    os.remove(archive)


def download(asset, folder):
    if not asset:
        sys.exit("no build to download: the uploading job set no asset output")
    # An id comes from the uploading job's output; a name or pattern is checked against this run's logs.
    for asset_id, digest in (
        [(asset, None)] if asset.isdigit() else assets_of_run(asset)
    ):
        download_one(asset_id, folder, digest)


command, *rest = sys.argv[1:]
if command == "upload":
    name, *paths = rest
    optional = "--optional" in paths
    upload(name, [path for path in paths if path != "--optional"], optional)
elif command == "download":
    download(*rest)
else:
    sys.exit(f"unknown command {command}")
