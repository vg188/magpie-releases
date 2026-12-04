import base64
import copy
import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from feed import EXPECTED, channel_picks, compare_versions, ordered, prepare, publish, verify_bundle, verify_manifest, verify_run


def release(version, at, urgent=False):
    return {"version": version, "published_at": at, "manifest": {"notes": "**Urgent release:** fix" if urgent else "normal"}}


class UpdatePicks(unittest.TestCase):
    def test_semver_and_fork_sequence(self):
        self.assertGreater(compare_versions("0.1.5470-vg188.retry.10", "0.1.5470-vg188.retry.2"), 0)
        self.assertGreater(compare_versions("0.1.5470", "0.1.5470-vg188.retry.2"), 0)
        self.assertGreater(compare_versions("0.1.5471-vg188.retry.1", "0.1.5470-vg188.retry.10"), 0)
        self.assertEqual(compare_versions("0.1.5470+first", "0.1.5470+second"), 0)
        with self.assertRaises(ValueError):
            compare_versions("bad", "0.1.5470")

    def test_an_older_late_publication_never_replaces_latest(self):
        records = [release("0.1.5471-vg188.retry.2", "2026-12-03T12:00:00Z"),
                   release("0.1.5470-vg188.retry.2", "2026-12-03T13:00:00Z")]
        self.assertEqual(ordered(records)[0]["version"], "0.1.5471-vg188.retry.2")

    def test_first_release_bootstraps_every_channel(self):
        records = [release("0.1.5470-vg188.retry.2", "2026-12-03T12:00:00Z")]
        picks = channel_picks(records, datetime(2026, 12, 3, 13, tzinfo=timezone.utc))
        self.assertEqual({r["version"] for r in picks.values()}, {"0.1.5470-vg188.retry.2"})

    def test_stable_and_daily_have_their_own_cutoffs(self):
        records = [release("0.1.5472-vg188.retry.1", "2026-12-03T12:00:00Z"),
                   release("0.1.5471-vg188.retry.1", "2026-12-02T19:00:00Z"),
                   release("0.1.5470-vg188.retry.1", "2026-11-26T12:00:00Z")]
        picks = channel_picks(records, datetime(2026, 12, 3, 13, tzinfo=timezone.utc))
        self.assertEqual(picks["latest"]["version"], "0.1.5472-vg188.retry.1")
        self.assertEqual(picks["daily"]["version"], "0.1.5471-vg188.retry.1")
        self.assertEqual(picks["stable"]["version"], "0.1.5470-vg188.retry.1")

    def test_urgent_release_advances_both_channels(self):
        records = [release("0.1.5472-vg188.retry.1", "2026-12-03T12:00:00Z", urgent=True),
                   release("0.1.5470-vg188.retry.1", "2026-11-26T12:00:00Z")]
        picks = channel_picks(records, datetime(2026, 12, 3, 13, tzinfo=timezone.utc))
        self.assertEqual({r["version"] for r in picks.values()}, {"0.1.5472-vg188.retry.1"})


class PublisherPermissions(unittest.TestCase):
    def test_can_publish_when_publisher_branch_advances(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        dist = Path(directory.name)
        names = EXPECTED | {"SHA256SUMS", "SHA256SUMS.sig"}
        for name in names:
            (dist / name).write_bytes(("cloud release file: " + name).encode())
        published = []

        def github(arguments, **kwargs):
            if arguments[:3] == ["gh", "release", "view"]:
                return subprocess.CompletedProcess(arguments, 1)
            if arguments[:3] != ["gh", "release", "create"]:
                self.fail("Unexpected GitHub operation")
            target = arguments[arguments.index("--target") + 1]
            if target != "main":
                raise subprocess.CalledProcessError(1, arguments, stderr="HTTP 403: Resource not accessible by integration")
            uploaded = {Path(value).name for value in arguments[4:arguments.index("--repo")]}
            self.assertEqual(uploaded, names)
            note = Path(arguments[arguments.index("--notes-file") + 1]).read_text(encoding="utf-8")
            self.assertIn("b" * 40, note)
            self.assertIn("a" * 40, note)
            published.append(arguments[3])
            return subprocess.CompletedProcess(arguments, 0)

        config = {"source_repository": "test/magpie", "release_repository": "test/magpie-releases"}
        with patch.dict("os.environ", {"GITHUB_SHA": "a" * 40}), \
                patch("feed.gh_json", return_value={"status": "ahead"}), \
                patch("feed.subprocess.run", side_effect=github), redirect_stdout(io.StringIO()):
            try:
                publish(dist, "0.1.5475-vg188.retry.2", "b" * 40, config)
            except subprocess.CalledProcessError as error:
                self.fail("Validated publication failed after publisher main advanced: " + error.stderr)
        self.assertEqual(published, ["v0.1.5475-vg188.retry.2"])

    def test_source_outside_main_is_refused_before_publication(self):
        config = {"source_repository": "test/magpie", "release_repository": "test/magpie-releases"}
        for status in ("behind", "diverged"):
            with self.subTest(status=status), patch.dict("os.environ", {"GITHUB_SHA": "a" * 40}), \
                    patch("feed.gh_json", return_value={"status": status}), patch("feed.subprocess.run") as github:
                with self.assertRaisesRegex(ValueError, "not on the source main branch"):
                    publish(Path("unused"), "0.1.5475-vg188.retry.2", "b" * 40, config)
                github.assert_not_called()


class VerifiedRuns(unittest.TestCase):
    def setUp(self):
        self.config = {"release_repository": "test/magpie-releases"}
        self.workflow = {"status": "completed", "conclusion": "failure", "head_branch": "main",
                         "path": ".github/workflows/release.yml", "head_sha": "a" * 40}
        names = ["metadata", "tooling", "Windows desktop and cross-platform CLI",
                 "Linux desktop (amd64)", "Linux desktop (arm64)", "macOS desktop (amd64)", "macOS desktop (arm64)",
                 "Windows desktop smoke check", "verify / Formatting and UI guards", "verify / Custom policy race checks",
                 "verify / Backend (ubuntu-latest)", "verify / Backend (windows-latest)",
                 "verify / Pages (chromium, policy)", "verify / Pages (chromium, routing)", "verify / Pages (chromium, updates)", "verify / Pages (chromium, upstream)",
                 "verify / Pages (webkit, policy)", "verify / Pages (webkit, routing)", "verify / Pages (webkit, updates)", "verify / Pages (webkit, upstream)"]
        self.checks = [{"id": number, "run_attempt": 1, "name": name, "status": "completed", "conclusion": "success"}
                       for number, name in enumerate(names, 1)]
        self.jobs = self.checks + [
            {"id": 100, "run_attempt": 1, "name": "Signed release and update branch", "status": "completed", "conclusion": "failure"},
            {"id": 101, "run_attempt": 1, "name": "Verify the published update feed with the built CLI", "status": "completed", "conclusion": "skipped"}]
        self.compare = {"status": "ahead"}

    def github(self, endpoint):
        if "/jobs?" in endpoint:
            page = int(endpoint.rsplit("page=", 1)[1])
            return {"jobs": self.jobs[(page - 1) * 100:page * 100]}
        if "/compare/" in endpoint:
            return self.compare
        return self.workflow

    def validate(self):
        with patch("feed.gh_json", side_effect=self.github), redirect_stdout(io.StringIO()):
            verify_run("123", self.config)

    def test_failed_publication_can_reuse_all_successful_checks(self):
        self.validate()

    def test_recovery_refuses_each_missing_or_failed_verification(self):
        original = copy.deepcopy(self.jobs)
        for check in self.checks:
            for fault in ("missing", "failure", "in_progress"):
                with self.subTest(check=check["name"], fault=fault):
                    self.jobs = copy.deepcopy(original)
                    item = next(job for job in self.jobs if job["name"] == check["name"])
                    if fault == "missing":
                        self.jobs.remove(item)
                    elif fault == "failure":
                        item["conclusion"] = "failure"
                    else:
                        item["status"] = "in_progress"
                    with self.assertRaises(ValueError):
                        self.validate()

    def test_an_older_pass_cannot_hide_a_later_failed_attempt(self):
        self.jobs.append(dict(self.checks[0], id=200, run_attempt=2, conclusion="failure"))
        with self.assertRaises(ValueError):
            self.validate()

    def test_unknown_job_attempts_fail_closed(self):
        self.jobs[0].pop("run_attempt")
        with self.assertRaises(ValueError):
            self.validate()

    def test_recovery_checks_every_page_and_additional_checks(self):
        self.jobs += [dict(self.checks[0], id=300 + number, name=f"Extra check {number}") for number in range(80)]
        self.jobs.append(dict(self.checks[0], id=400, name="Extra required check", conclusion="failure"))
        with self.assertRaises(ValueError):
            self.validate()

    def test_unfinished_or_unrelated_workflows_cannot_be_reused(self):
        for field, value in (("status", "in_progress"), ("head_branch", "other"),
                             ("path", ".github/workflows/ci.yml"), ("head_sha", "unknown")):
            with self.subTest(field=field):
                original = dict(self.workflow)
                self.workflow[field] = value
                with self.assertRaises(ValueError):
                    self.validate()
                self.workflow = original
        self.compare = {"status": "diverged"}
        with self.assertRaises(ValueError):
            self.validate()


class SignedManifests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key_directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.key_directory.cleanup)
        key = Path(cls.key_directory.name) / "test-key.pem"
        subprocess.run(["openssl", "genpkey", "-algorithm", "ED25519", "-out", str(key)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.private = key.read_text(encoding="utf-8")
        public = subprocess.check_output(["openssl", "pkey", "-in", str(key), "-pubout", "-outform", "DER"])[-32:]
        cls.config = {"source_repository": "test/magpie", "release_repository": "test/magpie-releases",
                      "update_branch": "updates", "signing_key": base64.b64encode(public).decode()}

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dist = Path(directory.name)
        self.version = "0.1.5475-vg188.retry.2"
        for name in EXPECTED - {"BUILD-INFO.txt"}:
            (self.dist / name).write_bytes(("test payload: " + name).encode())
        with patch.dict("os.environ", {"UPDATE_SIGNING_KEY": self.private}), redirect_stdout(io.StringIO()):
            prepare(self.dist, self.version, "a" * 40, "https://github.com/test/magpie-releases/actions/runs/1", self.config)
        sums = (self.dist / "SHA256SUMS").read_text(encoding="utf-8")
        hashes = {line.split()[1]: line.split()[0] for line in sums.splitlines()}
        self.manifest = {"version": self.version,
                         "signed": {"sums": sums, "sig": (self.dist / "SHA256SUMS.sig").read_text().strip()},
                         "assets": {name: {"url": self.asset_url(name), "sha256": hashes[name],
                                           "size": (self.dist / name).stat().st_size} for name in EXPECTED}}

    def asset_url(self, name, version=None):
        return f"https://github.com/test/magpie-releases/releases/download/v{version or self.version}/{name}"

    def test_prepared_files_have_a_signature_the_feed_accepts(self):
        verify_manifest(self.manifest, self.config)
        self.assertEqual(set(p.name for p in self.dist.iterdir()), EXPECTED | {"SHA256SUMS", "SHA256SUMS.sig"})
        info = (self.dist / "BUILD-INFO.txt").read_text()
        self.assertIn("Commit: " + "a" * 40, info)
        self.assertIn("Update branch: updates", info)

    def test_checksum_wire_bytes_ignore_platform_text_newlines(self):
        original = Path.write_text

        def windows_text(path, text, *args, **kwargs):
            if path.name == "SHA256SUMS":
                return path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
            return original(path, text, *args, **kwargs)

        with patch.dict("os.environ", {"UPDATE_SIGNING_KEY": self.private}), \
                patch("pathlib.Path.write_text", windows_text), redirect_stdout(io.StringIO()):
            prepare(self.dist, self.version, "a" * 40,
                    "https://github.com/test/magpie-releases/actions/runs/1", self.config)
        self.assertNotIn(b"\r", (self.dist / "SHA256SUMS").read_bytes(),
                         "signed checksum bytes changed with platform newline translation")

    def test_altered_signed_hashes_cannot_publish_a_different_file(self):
        manifest = copy.deepcopy(self.manifest)
        name = "magpie-windows-amd64.exe"
        digest = manifest["assets"][name]["sha256"]
        manifest["signed"]["sums"] = manifest["signed"]["sums"].replace(digest, "f" * 64)
        manifest["assets"][name]["sha256"] = "f" * 64
        with self.assertRaises(subprocess.CalledProcessError):
            verify_manifest(manifest, self.config)

    def test_a_signature_cannot_be_replayed_under_a_new_version(self):
        manifest = copy.deepcopy(self.manifest)
        manifest["version"] = "0.1.5476-vg188.retry.2"
        for name, asset in manifest["assets"].items():
            asset["url"] = self.asset_url(name, manifest["version"])
        with self.assertRaises(subprocess.CalledProcessError):
            verify_manifest(manifest, self.config)

    def test_another_publisher_key_cannot_verify_the_release(self):
        config = dict(self.config, signing_key=base64.b64encode(bytes(range(32))).decode())
        with self.assertRaises(subprocess.CalledProcessError):
            verify_manifest(self.manifest, config)

    def test_unsigned_or_incomplete_manifests_are_refused(self):
        for fault in ("unsigned", "missing asset", "duplicate checksum"):
            with self.subTest(fault=fault):
                manifest = copy.deepcopy(self.manifest)
                if fault == "unsigned":
                    manifest.pop("signed")
                elif fault == "missing asset":
                    manifest["assets"].pop("magpie-windows-arm64.exe")
                else:
                    manifest["signed"]["sums"] += manifest["signed"]["sums"].splitlines()[0] + "\n"
                with self.assertRaises(ValueError):
                    verify_manifest(manifest, self.config)

    def test_assets_cannot_name_another_repository_or_disagree_with_signed_hashes(self):
        for changed in ({"url": "https://github.com/yetone/magpie-releases/releases/download/v0.1.5475/magpie-windows-amd64.exe"},
                        {"sha256": "0" * 64}, {"size": 0}):
            with self.subTest(changed=changed):
                manifest = copy.deepcopy(self.manifest)
                manifest["assets"]["magpie-windows-amd64.exe"].update(changed)
                with self.assertRaises(ValueError):
                    verify_manifest(manifest, self.config)

    def test_preparation_refuses_a_missing_platform_build(self):
        (self.dist / "magpie-darwin-arm64.dmg").unlink()
        with patch.dict("os.environ", {"UPDATE_SIGNING_KEY": self.private}), self.assertRaisesRegex(ValueError, "missing"):
            prepare(self.dist, self.version, "a" * 40, "https://github.com/test/magpie-releases/actions/runs/1", self.config)

    def test_recovery_verifies_the_original_signed_bundle(self):
        verify_bundle(self.dist, self.version, "a" * 40, "1", self.config)

    def test_recovery_refuses_payload_bytes_changed_after_signing(self):
        (self.dist / "magpie-windows-amd64.exe").write_bytes(b"changed executable")
        with self.assertRaises(ValueError):
            verify_bundle(self.dist, self.version, "a" * 40, "1", self.config)

    def test_a_valid_signature_for_other_source_cannot_be_reused(self):
        with patch.dict("os.environ", {"UPDATE_SIGNING_KEY": self.private}), redirect_stdout(io.StringIO()):
            prepare(self.dist, self.version, "b" * 40, "https://github.com/test/magpie-releases/actions/runs/1", self.config)
        with self.assertRaises(ValueError):
            verify_bundle(self.dist, self.version, "a" * 40, "1", self.config)

    def test_recovery_refuses_another_run_or_missing_file(self):
        with self.assertRaises(ValueError):
            verify_bundle(self.dist, self.version, "a" * 40, "2", self.config)
        (self.dist / "magpie-windows-arm64.exe").unlink()
        with self.assertRaises(ValueError):
            verify_bundle(self.dist, self.version, "a" * 40, "1", self.config)


if __name__ == "__main__":
    unittest.main()
