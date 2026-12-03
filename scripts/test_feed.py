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
from feed import EXPECTED, channel_picks, compare_versions, ordered, prepare, verify_manifest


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


if __name__ == "__main__":
    unittest.main()
