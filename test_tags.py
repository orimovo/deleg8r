"""Exercise the publishing script against an isolated Git remote."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parent / ".github/scripts/tag-merge.sh"


class MergeTags(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.git("init", "--bare", "remote.git")
        self.git("init", "-b", "main")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "user.name", "Test")
        self.git("config", "commit.gpgsign", "false")
        self.git("remote", "add", "origin", "remote.git")
        self.first = self.commit()

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.work, text=True,
                                       stderr=subprocess.PIPE).strip()

    def commit(self):
        self.git("commit", "--allow-empty", "-m", "merge")
        self.git("push", "origin", "HEAD:main")
        return self.git("rev-parse", "HEAD")

    def publish(self, target, success=True, event="workflow_dispatch"):
        result = subprocess.run(["bash", str(SCRIPT), target, event], cwd=self.work,
                                env=dict(os.environ, PATH=f"{self.work}:{os.environ['PATH']}",
                                         GITHUB_REPOSITORY="example/repo"),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
        self.git("fetch", "--force", "--tags", "origin")

    def tags(self):
        return {ref.split("/")[-1]: sha for sha, ref in
                (line.split() for line in self.git("ls-remote", "--tags", "--refs", "origin").splitlines())}

    @unittest.skipUnless(shutil.which("jq"), "needs the workflow runner's jq")
    def test_push_requires_exact_main_merge_and_retries_indexing(self):
        def command(name, script):
            file = self.work / name
            file.write_text("#!/bin/sh\nset -eu\n" + script)
            file.chmod(0o755)

        command("sleep", "touch retried")
        command("gh", f"""test "$*" = "api --paginate repos/example/repo/commits/{self.first}/pulls"
if test -f retried; then cat prs.json; else echo '[]'; fi
""")
        merged = {"base": {"ref": "main"}, "merged_at": "2026-12-12", "merge_commit_sha": self.first}
        prs = self.work / "prs.json"
        prs.write_text(json.dumps([dict(merged, base={"ref": "dev"}), dict(merged, merged_at=None),
                                   dict(merged, merge_commit_sha="f" * 40)]))
        self.publish(self.first, event="push")
        self.assertEqual(self.tags(), {})
        (self.work / "retried").unlink()
        prs.write_text(json.dumps([merged]))
        self.publish(self.first, event="push")
        self.assertTrue((self.work / "retried").exists())
        self.assertEqual(self.tags(), {"v0.1.0": self.first, "latest": self.first})
        command("gh", "exit 1")
        self.publish(self.first, success=False, event="push")

    def test_exact_merge_reruns_and_late_events(self):
        second = self.commit()
        self.publish(self.first)
        self.assertEqual(self.tags(), {"v0.1.0": self.first, "latest": self.first})
        self.publish(self.first)
        self.publish(second)
        self.publish(self.first)
        self.assertEqual(self.tags(), {"v0.1.0": self.first, "v0.1.1": second, "latest": second})

    def test_numeric_patch_and_prereleases(self):
        for tag in ("v1.2.9", "v1.2.10", "v4.0.0-rc.1", "test"):
            self.git("tag", tag)
        second = self.commit()
        self.publish(second)
        self.assertEqual(self.tags(), {"v1.2.11": second, "latest": second})

    def test_unmerged_commit_rejected(self):
        self.git("commit", "--allow-empty", "-m", "not pushed")
        self.publish(self.git("rev-parse", "HEAD"), success=False)
        self.assertEqual(self.tags(), {})

    def test_stale_publisher_cannot_overwrite_latest(self):
        self.publish(self.first)
        second = self.commit()
        third = self.commit()
        self.git("push", "--force", "origin", third + ":refs/tags/latest")
        self.publish(second, success=False)
        self.assertEqual(self.tags(), {"v0.1.0": self.first, "latest": third})
