"""Exercise the real shell fragments locally, without dispatching a workflow.
Linux: python3 + PyYAML, bash, age, GNU tar/coreutils, pigz and 7z.
"""
import hashlib
import os
from pathlib import Path
import re
import secrets
import subprocess
import tempfile
import unittest

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/encrypted-bridge.yml"
JOBS = yaml.safe_load(WORKFLOW.read_text())["jobs"]


def step(job, name):
    return next(s for s in JOBS[job]["steps"] if s["name"] == name)


class ReturnTest(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        self.marker = self.root / "build/src/.bridge"
        self.marker.mkdir(parents=True)
        (self.marker / "fast-transport-v1").write_text("artifact-v1\n")
        self.outputs = self.root / "outputs"
        self.env = {
            "PATH": os.defpath + ":/usr/local/bin",
            "RUNNER_TEMP": str(self.root), "GITHUB_OUTPUT": str(self.outputs),
            "GITHUB_ENV": str(self.outputs), "SLUG": "linux-arm64",
            "CONTEXT_REPO": "test/allowed", "SELECTED_SLUGS": "linux-arm64",
            "SOURCE_SHA256": "0" * 64, "PUBLIC_VERSION": "test", "RECIPE": "shell",
        }

    def shell(self, script, fail=False):
        self.outputs.write_bytes(b"")
        r = subprocess.run(["bash", "-c", script], cwd=self.root, env=self.env,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.assertEqual(r.returncode == 0, not fail)
        return dict(row.split("=", 1) for row in self.outputs.read_text().splitlines())

    def select(self, policy):
        (self.marker / "release-pack-v2").write_bytes(policy)
        gate = step("build", "Select encrypted return route")
        self.assertIn("inputs.platforms == 'linux-arm64'", gate["if"])
        self.assertIn("inputs.recipe == 'shell'", gate["if"])
        digest = hashlib.sha256(b"test/allowed").hexdigest()
        script, n = re.subn(r"\b[0-9a-f]{64}\b", digest, gate["run"])
        self.assertEqual(n, 1)
        return self.shell(script)

    def test_policy(self):
        for bad in [b"", b"store-0\n", b"store-256", b"store-256\n\n",
                    b"store-256\ncompress-384\n", b"store-256\0\n", b"store-256 -mx=9\n"]:
            self.assertEqual(self.select(bad), {"enabled": "true"})
        self.assertEqual(self.select(b"store-256\n")["profile"], "store-256")
        self.env["CONTEXT_REPO"] = "test/other"
        self.assertEqual(self.select(b"store-256\n"), {})
        self.env["CONTEXT_REPO"] = "test/allowed"
        (self.marker / "fast-transport-v1").unlink()
        self.assertEqual(self.select(b"store-256\n"), {})

    def test_profile_guard(self):
        script = step("publish", "Validate release profile")["run"]
        for bad in ("store-0", "store-256\n", "other-384", "store-256;true"):
            self.env["PACK_PROFILE"] = bad
            self.shell(script, fail=True)
        self.env["PACK_PROFILE"] = "store-256"
        self.env["SELECTED_SLUGS"] = "linux-arm64 linux-amd64"
        self.shell(script, fail=True)

    def roundtrip(self, profile, corrupt=False, split=False):
        choice = self.select((profile + "\n").encode())
        self.assertEqual(choice.get("profile", ""), profile)
        self.env["PACK_PROFILE"] = profile
        if profile:
            opts = self.shell(step("publish", "Validate release profile")["run"])
            self.assertEqual(opts["VOLUME_MIB"], profile.split("-")[1])
            self.env.update(opts)
        src = self.root / "output"
        src.mkdir()
        if split:
            # Exercise multi-volume output without a 256 MiB fixture. The real
            # validated size was checked above; only scale down the 7z input.
            self.env["VOLUME_MIB"] = "1"
        sample = os.urandom((2 * 1024**2 if split else 128 * 1024) + 1)
        (src / "example file.gz").write_bytes(sample)
        self.shell('set -eu; age-keygen -o ephemeral')
        self.env["OUTPUT_AGE_RECIPIENT"] = subprocess.check_output(
            ["age-keygen", "-y", "ephemeral"], cwd=self.root, text=True).strip()
        result = self.shell(step("build", "Encrypt intermediate output")["run"])
        ext = "tar.age" if profile.startswith("store-") else "tar.gz.age"
        self.assertEqual(result["file"], "output-linux-arm64." + ext)
        blob = self.root / result["file"]
        self.assertTrue(blob.read_bytes().startswith(b"age-encryption.org/"))
        if corrupt:
            blob.write_bytes(blob.read_bytes()[:-1])
        stage = self.root / "bridge-return"
        stage.mkdir()
        blob.rename(stage / blob.name)
        self.shell(step("publish", "Stage single encrypted intermediate")["run"])
        # Skip system package management and production unwrap; all keys here
        # are disposable and generated in this test's temporary directory.
        self.env["OUTPUT_PASSPHRASE"] = secrets.token_hex(16)
        pack = step("publish", "Package password-encrypted release")["run"]
        body = 'set -euo pipefail\neph=ephemeral\nmkdir output\n' + pack.split("mkdir output\n", 1)[1]
        self.shell(body, fail=corrupt)
        if corrupt:
            self.assertFalse(list(self.root.glob("*.7z.*")))
            return
        self.shell('''set -euo pipefail
            sha256sum -c artifact-test.7z.sha256
            if 7z l -pINVALID artifact-test.7z.001; then exit 1; fi
            7z x -p"$OUTPUT_PASSPHRASE" -oout artifact-test.7z.001
            cd out
            sha256sum -c SHA256SUMS
            grep -Fxq public_version=test BRIDGE-MANIFEST.txt
        ''')
        self.assertTrue((self.root / "out/linux-arm64/example file.gz").read_bytes() == sample)
        parts = sorted(self.root.glob("artifact-test.7z.0*"))
        self.assertEqual([p.suffix for p in parts], [".001", ".002", ".003"] if split else [".001"])
        if split:
            self.assertEqual(parts[0].stat().st_size, 1024**2)
            parts[1].unlink()
            self.shell("sha256sum -c artifact-test.7z.sha256", fail=True)

    def test_legacy(self):
        self.roundtrip("")

    def test_compressed(self):
        self.roundtrip("compress-384")

    def test_store(self):
        self.roundtrip("store-256")

    def test_split(self):
        self.roundtrip("store-384", split=True)

    def test_truncated(self):
        self.roundtrip("store-1400", corrupt=True)


if __name__ == "__main__":
    unittest.main()
