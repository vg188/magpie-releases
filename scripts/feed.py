"""Publish only complete signed fork releases and maintain their update branch."""

import argparse
import base64
import functools
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone

VERSION = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+([0-9A-Za-z.-]+))?$")
EXPECTED = {
    "magpie-cli-android-arm64",
    "magpie-cli-darwin-amd64", "magpie-cli-darwin-arm64",
    "magpie-cli-linux-amd64", "magpie-cli-linux-arm64",
    "magpie-cli-windows-amd64.exe", "magpie-cli-windows-arm64.exe",
    "magpie-darwin-amd64.zip", "magpie-darwin-arm64.zip",
    "magpie-darwin-amd64.dmg", "magpie-darwin-arm64.dmg",
    "magpie-linux-amd64", "magpie-linux-arm64",
    "magpie-windows-amd64.exe", "magpie-windows-arm64.exe", "BUILD-INFO.txt",
}
VERIFIED_JOBS = {
    "metadata", "tooling", "Windows desktop and cross-platform CLI",
    "Linux desktop (amd64)", "Linux desktop (arm64)",
    "macOS desktop (amd64)", "macOS desktop (arm64)", "Windows desktop smoke check",
    "verify / Formatting and UI guards", "verify / Custom policy race checks",
    "verify / Backend (ubuntu-latest)", "verify / Backend (windows-latest)",
    *{f"verify / Pages ({engine}, {suite})" for engine in ("chromium", "webkit")
      for suite in ("policy", "routing", "updates", "upstream")},
}


def compare_versions(left, right):
    a, b = VERSION.fullmatch(left), VERSION.fullmatch(right)
    if not a or not b:
        raise ValueError("Invalid release version")
    x, y = tuple(map(int, a.group(1, 2, 3))), tuple(map(int, b.group(1, 2, 3)))
    if x != y:
        return (x > y) - (x < y)
    x, y = a.group(4), b.group(4)
    if x == y:
        return 0
    if x is None or y is None:
        return 1 if x is None else -1
    for u, v in zip(x.split("."), y.split(".")):
        if u == v:
            continue
        if u.isdigit() and v.isdigit():
            return (int(u) > int(v)) - (int(u) < int(v))
        if u.isdigit() != v.isdigit():
            return -1 if u.isdigit() else 1
        return (u > v) - (u < v)
    return (len(x.split(".")) > len(y.split("."))) - (len(x.split(".")) < len(y.split(".")))


def ordered(records):
    return sorted(records, key=functools.cmp_to_key(lambda a, b: compare_versions(a["version"], b["version"])), reverse=True)


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def channel_picks(records, now):
    releases = ordered(records)
    if not releases:
        raise ValueError("No verified releases")
    now = now.astimezone(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    stable_cutoff = midnight - timedelta(days=now.weekday() + 3)
    daily_cutoff = midnight.replace(hour=20)
    if now < daily_cutoff:
        daily_cutoff -= timedelta(days=1)
    picks = {"latest": releases[0]}
    for name, cutoff in (("stable", stable_cutoff), ("daily", daily_cutoff)):
        eligible = [r for r in releases if parse_time(r["published_at"]) <= cutoff or urgent(r)]
        picks[name] = eligible[0] if eligible else releases[-1]
    return picks


def urgent(record):
    return any(line.startswith("**Urgent release:**") for line in record["manifest"].get("notes", "").splitlines())


def run(arguments, **kwargs):
    return subprocess.run(arguments, check=True, **kwargs)


def gh_json(endpoint):
    return json.loads(subprocess.check_output(["gh", "api", endpoint], text=True))


def verify_run(run_id, config):
    if not re.fullmatch(r"[1-9][0-9]*", run_id):
        raise ValueError("Invalid verified workflow run")
    repo = config["release_repository"]
    workflow = gh_json(f"repos/{repo}/actions/runs/{run_id}")
    if (workflow.get("status") != "completed" or workflow.get("head_branch") != "main"
            or workflow.get("path") != ".github/workflows/release.yml"
            or not re.fullmatch(r"[a-f0-9]{40}", workflow.get("head_sha", ""))):
        raise ValueError("Recovery requires a completed release workflow from main")
    if gh_json(f"repos/{repo}/compare/{workflow['head_sha']}...main")["status"] not in ("ahead", "identical"):
        raise ValueError("The verified publisher is not on main")
    jobs = {}
    page = 1
    while True:
        response = gh_json(f"repos/{repo}/actions/runs/{run_id}/jobs?filter=all&per_page=100&page={page}")
        for job in response["jobs"]:
            name = job["name"]
            if not isinstance(job.get("run_attempt"), int) or not isinstance(job.get("id"), int):
                raise ValueError("Unknown verification job attempt")
            key = (job["run_attempt"], job["id"])
            if name not in jobs or key > (jobs[name]["run_attempt"], jobs[name]["id"]):
                jobs[name] = job
        if len(response["jobs"]) < 100:
            break
        page += 1
    excluded = {"Signed release and update branch", "Verify the published update feed with the built CLI"}
    if not VERIFIED_JOBS.issubset(jobs) or any(
            job.get("status") != "completed" or job.get("conclusion") != "success"
            for name, job in jobs.items() if name not in excluded):
        raise ValueError("Recovery requires every backend, browser, build and smoke check to pass")
    print(f"Verified every check in the completed release workflow {run_id}")


def verify_bundle(dist, version, source_sha, run_id, config):
    if (not VERSION.fullmatch(version) or not re.fullmatch(r"[a-f0-9]{40}", source_sha)
            or not re.fullmatch(r"[1-9][0-9]*", run_id)):
        raise ValueError("Invalid recovery build metadata")
    names = {path.name for path in dist.iterdir() if path.is_file()}
    if names != EXPECTED | {"SHA256SUMS", "SHA256SUMS.sig"}:
        raise ValueError("Incomplete signed recovery bundle")
    sums = (dist / "SHA256SUMS").read_text(encoding="utf-8")
    prefix = f"https://github.com/{config['release_repository']}/releases/download/v{version}/"
    assets = {}
    for name in EXPECTED:
        digest = hashlib.sha256()
        with (dist / name).open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        assets[name] = {"url": prefix + name, "sha256": digest.hexdigest(), "size": (dist / name).stat().st_size}
    verify_manifest({"version": version, "signed": {
        "sums": sums, "sig": (dist / "SHA256SUMS.sig").read_text(encoding="ascii").strip()},
        "assets": assets}, config)
    info = {}
    for line in (dist / "BUILD-INFO.txt").read_text(encoding="utf-8").splitlines():
        name, separator, value = line.partition(": ")
        if not separator or name in info:
            raise ValueError("Unknown or ambiguous signed build information")
        info[name] = value
    expected_info = {"Repository": config["source_repository"], "Commit": source_sha, "Version": version,
                     "Release repository": config["release_repository"], "Update branch": config["update_branch"],
                     "Run": f"https://github.com/{config['release_repository']}/actions/runs/{run_id}"}
    for name, expected in expected_info.items():
        if info.get(name) != expected:
            raise ValueError("The signed recovery build differs from the requested source, version or run")
    print(f"Verified all {len(names)} signed recovery files for {source_sha}")


def verify_manifest(manifest, config):
    version = manifest["version"]
    if not VERSION.fullmatch(version):
        raise ValueError("Invalid manifest version")
    signed = manifest.get("signed")
    if not signed:
        raise ValueError("Unsigned update manifest")
    repo = config["release_repository"]
    prefix = f"https://github.com/{repo}/releases/download/v{version}/"
    sums = {}
    for line in signed["sums"].splitlines():
        match = re.fullmatch(r"([a-fA-F0-9]{64})\s+\*?([^/\\\s]+)", line)
        if not match or match.group(2) in sums:
            raise ValueError("Malformed signed checksum list")
        sums[match.group(2)] = match.group(1).lower()
    if set(sums) != EXPECTED or set(manifest["assets"]) != EXPECTED:
        raise ValueError("Incomplete release manifest")
    for name, asset in manifest["assets"].items():
        if asset["sha256"] != sums[name] or asset["url"] != prefix + name or asset["size"] <= 0:
            raise ValueError("Manifest asset does not match signed release")
    public = base64.b64decode(config["signing_key"], validate=True)
    signature = base64.b64decode(signed["sig"].strip(), validate=True)
    if len(public) != 32 or len(signature) != 64:
        raise ValueError("Invalid signing configuration")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "public.der").write_bytes(bytes.fromhex("302a300506032b6570032100") + public)
        (root / "signature").write_bytes(signature)
        (root / "message").write_bytes(("magpie release " + version + "\n" + signed["sums"]).encode())
        run(["openssl", "pkeyutl", "-verify", "-pubin", "-keyform", "DER", "-inkey", str(root / "public.der"),
             "-rawin", "-in", str(root / "message"), "-sigfile", str(root / "signature")], stdout=subprocess.DEVNULL)


def prepare(dist, version, source_sha, run_url, config):
    if not VERSION.fullmatch(version) or not re.fullmatch("[a-f0-9]{40}", source_sha):
        raise ValueError("Invalid build metadata")
    info = (f"Repository: {config['source_repository']}\nCommit: {source_sha}\nVersion: {version}\n"
            f"Release repository: {config['release_repository']}\nUpdate branch: {config['update_branch']}\nRun: {run_url}\n")
    (dist / "BUILD-INFO.txt").write_text(info, encoding="utf-8")
    names = {p.name for p in dist.iterdir() if p.is_file()} - {"SHA256SUMS", "SHA256SUMS.sig"}
    if names != EXPECTED:
        raise ValueError(f"Release files differ: missing {EXPECTED - names}, extra {names - EXPECTED}")
    lines = []
    for name in sorted(names):
        digest = hashlib.sha256()
        with (dist / name).open("rb") as source:
            for chunk in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(chunk)
        lines.append(f"{digest.hexdigest()}  {name}\n")
    (dist / "SHA256SUMS").write_bytes("".join(lines).encode("utf-8"))
    private = os.environ.get("UPDATE_SIGNING_KEY", "")
    if not private:
        raise ValueError("Independent signing key is missing")
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        key = root / "key.pem"
        key.write_text(private, encoding="utf-8")
        key.chmod(0o600)
        public = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"])[-32:]
        if base64.b64encode(public).decode() != config["signing_key"]:
            raise ValueError("The signing key differs from the compiled verification key")
        message = root / "message"
        message.write_bytes(("magpie release " + version + "\n").encode() + (dist / "SHA256SUMS").read_bytes())
        run(["openssl", "pkeyutl", "-sign", "-inkey", str(key), "-rawin", "-in", str(message), "-out", str(root / "sig")])
        signature = base64.b64encode((root / "sig").read_bytes()).decode() + "\n"
        (dist / "SHA256SUMS.sig").write_text(signature, encoding="ascii")
    print(f"Prepared and independently signed {len(names) + 2} release files")


def publish(dist, version, source_sha, config):
    source_repo, repo = config["source_repository"], config["release_repository"]
    publisher_sha = os.environ.get("GITHUB_SHA", "")
    if not re.fullmatch("[a-f0-9]{40}", publisher_sha):
        raise ValueError("A full release workflow commit SHA is required")
    compare = gh_json(f"repos/{source_repo}/compare/{source_sha}...main")
    if compare["status"] not in ("identical", "ahead"):
        raise ValueError("The source commit is not on the source main branch")
    tag = "v" + version
    existing = subprocess.run(["gh", "release", "view", tag, "--repo", repo], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if existing.returncode == 0:
        with tempfile.TemporaryDirectory() as directory:
            run(["gh", "release", "download", tag, "--repo", repo, "--pattern", "SHA256SUMS", "--dir", directory])
            if (Path(directory) / "SHA256SUMS").read_bytes() != (dist / "SHA256SUMS").read_bytes():
                raise ValueError("An existing version contains different bytes")
    else:
        note_path = Path("release-notes") / (version + ".md")
        body = (note_path.read_text(encoding="utf-8") if note_path.exists() else
                "Custom provider retry policies and independent signed updates.\n\n"
                "<!-- lang:zh -->\n支持自定义供应商重试策略和独立签名更新。\n")
        english, marker, chinese = body.partition("<!-- lang:zh -->")
        notes = (english.strip() + "\n\n"
                 f"Source commit: `{source_sha}`. All builds and tests ran in GitHub Actions.\n"
                 f"Publisher workflow commit: `{publisher_sha}`.\n"
                 "macOS builds are ad-hoc signed and not Apple notarized. Windows builds have no Authenticode certificate.\n")
        if marker:
            notes += ("\n<!-- lang:zh -->\n\n" + chinese.strip() + "\n\n"
                      f"源码提交：`{source_sha}`。所有编译和测试均在 GitHub Actions 执行。\n"
                      f"发布工作流提交：`{publisher_sha}`。\n"
                      "macOS 包使用 ad-hoc 签名，未经过 Apple 公证；Windows 包没有 Authenticode 证书。\n")
        with tempfile.TemporaryDirectory() as directory:
            note = Path(directory) / "notes.md"
            note.write_text(notes, encoding="utf-8")
            run(["gh", "release", "create", tag, *[str(dist / n) for n in sorted(EXPECTED | {"SHA256SUMS", "SHA256SUMS.sig"})],
                 "--repo", repo, "--target", "main", "--title", f"Magpie {version} (vg188)", "--notes-file", str(note), "--latest=false"])
    print(f"Complete release available: {repo} {tag}")


def refresh(directory, version, dist, config, now=None):
    history_path = directory / "index.json"
    history = json.loads(history_path.read_text(encoding="utf-8"))["releases"] if history_path.exists() else []
    if version:
        release = gh_json(f"repos/{config['release_repository']}/releases/tags/v{version}")
        assets = {a["name"]: a for a in release["assets"]}
        if set(assets) != EXPECTED | {"SHA256SUMS", "SHA256SUMS.sig"} or release["draft"]:
            raise ValueError("GitHub has not published every release asset")
        sums = (dist / "SHA256SUMS").read_text(encoding="utf-8")
        hashes = {line.split()[1]: line.split()[0] for line in sums.splitlines()}
        manifest = {
            "version": version, "notes": release["body"], "url": release["html_url"],
            "signed": {"sums": sums, "sig": (dist / "SHA256SUMS.sig").read_text(encoding="ascii").strip()},
            "assets": {name: {"url": assets[name]["browser_download_url"], "github": assets[name]["browser_download_url"],
                              "api": assets[name]["url"], "size": assets[name]["size"], "sha256": hashes[name]} for name in EXPECTED},
        }
        verify_manifest(manifest, config)
        history = [r for r in history if r["version"] != version]
        history.append({"version": version, "published_at": release["published_at"], "manifest": manifest})
    for record in history:
        verify_manifest(record["manifest"], config)
        if record["version"] != record["manifest"]["version"]:
            raise ValueError("History version mismatch")
    if not history:
        print("No complete signed release has been published yet")
        return
    history = ordered(history)
    picks = channel_picks(history, now or datetime.now(timezone.utc))
    directory.mkdir(parents=True, exist_ok=True)
    write_json(directory / "index.json", {"releases": history})
    for name, record in picks.items():
        write_json(directory / f"{name}.json", record["manifest"])
    write_json(directory / "notes.json", {"releases": [
        {"version": r["version"], "notes": r["manifest"]["notes"], "url": r["manifest"]["url"]} for r in history]})
    run(["gh", "release", "edit", "v" + picks["latest"]["version"], "--repo", config["release_repository"], "--latest"])
    print("Update picks:", {name: value["version"] for name, value in picks.items()})


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("prepare", "publish", "refresh", "verify-run", "verify-bundle"))
    parser.add_argument("--config", type=Path, default=Path("update-config.json"))
    parser.add_argument("--dist", type=Path, default=Path("dist"))
    parser.add_argument("--version", default="")
    parser.add_argument("--source-sha", default="")
    parser.add_argument("--run-url", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--branch-directory", type=Path)
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    if args.action == "verify-run":
        verify_run(args.run_id, config)
    elif args.action == "verify-bundle":
        verify_bundle(args.dist, args.version, args.source_sha, args.run_id, config)
    elif args.action == "prepare":
        prepare(args.dist, args.version, args.source_sha, args.run_url, config)
    elif args.action == "publish":
        publish(args.dist, args.version, args.source_sha, config)
    else:
        refresh(args.branch_directory, args.version, args.dist, config)


if __name__ == "__main__":
    main()
