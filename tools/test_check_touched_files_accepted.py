#!/usr/bin/env python3
"""Tests for tools/check_touched_files_accepted.py — before a pull request
merges, every registered file it touched is accepted by the live design.

Hermetic and stdlib-only: each case builds a real git repository whose history
holds an item-layout design copy that a later commit retires (as reflow2's own
did on 2026-10-30), branches off it, changes files, and runs the tool as a
subprocess, with the live design's reply written by hand in the shape
`reconcile_artifacts` returns. What is pinned:

- the files are placed by `location` from the copy found in git history, with
  no export and no network; a local export and `--map` add to it;
- each file is hashed AS COMMITTED, so an uncommitted edit changes nothing;
- with no reply there is no verdict (exit 2) and the exact call is printed;
- a file the live design reports changed fails (exit 1) and is named, through
  a hub's prefixed ids too; a deletion the design retired passes;
- a reply that does not account for every artifact asked, or is about other
  content than what is committed now, is no verdict (exit 2), never a pass;
- a change touching no registered file passes without asking anything.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import design_io  # noqa: E402

TOOL = pathlib.Path(__file__).resolve().parent / "check_touched_files_accepted.py"


def sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


class TouchedFilesAccepted(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="touched-accepted-test-")
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        for args in (["init", "-q", "-b", "main"], ["config", "user.email", "t@t"],
                     ["config", "user.name", "t"], ["config", "commit.gpgsign", "false"]):
            self.git(*args)
        self.write("src/a.rs", "fn a() {}\n")
        self.write("src/b.rs", "fn b() {}\n")
        self.write("README.md", "hello\n")
        layout = pathlib.Path(design_io.ITEMS_REL)
        self.write(str(layout / "design.json"), json.dumps({"graph_id": "reflow2"}))
        for aid, loc in (("art:a", "src/a.rs"), ("art:b", "src/b.rs")):
            node = {"node_id": aid, "node_type": "Artifact",
                    "properties": {"location": loc, "checksum": "sha256:old"}}
            self.write(str(layout / design_io.node_rel_path("Artifact", aid)), json.dumps(node))
        self.commit("the design is committed")
        self.git("rm", "-r", "-q", str(layout))
        self.commit("the design copy retires")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("checkout", "-q", "-b", "feat/x")

    def tearDown(self):
        self._tmp.cleanup()

    # -- helpers --------------------------------------------------------------

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout

    def write(self, rel: str, text: str) -> None:
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg: str) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", msg)

    def reply(self, name: str, doc) -> str:
        p = self.tmp / name
        p.write_text(json.dumps(doc))
        return str(p)

    def run_tool(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, str(TOOL), "--root", str(self.repo), *args],
                              capture_output=True, text=True)

    def calls(self, out: str) -> list[dict]:
        return [json.loads(l) for l in out.splitlines() if l.startswith("{")]

    # -- cases ----------------------------------------------------------------

    def test_no_reply_is_no_verdict_and_prints_the_call_for_the_committed_content(self):
        self.write("src/a.rs", "fn a() { 1 }\n")
        self.commit("change a")
        self.write("src/a.rs", "an uncommitted edit, which does not merge\n")
        r = self.run_tool("--member", "reflow2")
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("NO VERDICT YET", r.stdout)
        self.assertIn("parent of", r.stdout, "it says the copy came from git history")
        calls = self.calls(r.stdout)
        self.assertEqual(len(calls), 1, r.stdout)
        self.assertEqual(calls[0]["member"], "reflow2")
        self.assertIs(calls[0]["record_events"], False, "asking must write nothing")
        self.assertEqual(calls[0]["observed"],
                         [{"artifact_id": "art:a", "present": True, "checksum": sha("fn a() { 1 }\n")}])

    def test_an_accepted_file_passes(self):
        self.write("src/a.rs", "fn a() { 1 }\n")
        self.commit("change a")
        rep = self.reply("r.json", {"findings": [], "unchanged": 1})
        r = self.run_tool("--reply", rep)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("OK: the live design accepts all 1", r.stdout)

    def test_an_unaccepted_file_fails_and_is_named_through_a_hubs_prefixed_ids(self):
        self.write("src/a.rs", "fn a() { 1 }\n")
        self.write("src/b.rs", "fn b() { 2 }\n")
        self.commit("change a and b")
        rep = self.reply("r.json", {"structuredContent": {"unchanged": 1, "findings": [
            {"artifact_id": "reflow2:art:b", "kind": "checksum_change",
             "observed_checksum": sha("fn b() { 2 }\n")}]}})
        r = self.run_tool("--reply", rep)
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn("src/b.rs  art:b  checksum_change", r.stdout)
        self.assertNotIn("src/a.rs  art:a", r.stdout)

    def test_a_reply_that_does_not_account_for_every_artifact_is_no_verdict(self):
        self.write("src/a.rs", "fn a() { 1 }\n")
        self.write("src/b.rs", "fn b() { 2 }\n")
        self.commit("change a and b")
        rep = self.reply("r.json", {"findings": [], "unchanged": 1})
        r = self.run_tool("--reply", rep)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("accounts for 1", r.stdout)

    def test_a_reply_about_other_content_is_no_verdict(self):
        self.write("src/a.rs", "fn a() { 1 }\n")
        self.commit("change a")
        rep = self.reply("r.json", {"unchanged": 0, "findings": [
            {"artifact_id": "art:a", "kind": "checksum_change", "observed_checksum": sha("older\n")}]})
        r = self.run_tool("--reply", rep)
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("ask again", r.stdout)

    def test_a_deletion_is_asked_as_absent_and_passes_only_when_retired(self):
        self.git("rm", "-q", "src/b.rs")
        self.commit("remove b")
        r = self.run_tool()
        self.assertEqual(self.calls(r.stdout)[0]["observed"], [{"artifact_id": "art:b", "present": False}])
        retired = self.reply("ok.json", {"unchanged": 0, "findings": [
            {"artifact_id": "art:b", "kind": "expected_absence", "observed_checksum": None}]})
        self.assertEqual(self.run_tool("--reply", retired).returncode, 0)
        missing = self.reply("bad.json", {"unchanged": 0, "findings": [
            {"artifact_id": "art:b", "kind": "missing_artifact", "observed_checksum": None}]})
        r = self.run_tool("--reply", missing)
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("src/b.rs  art:b  missing_artifact", r.stdout)

    def test_a_change_touching_no_registered_file_passes_without_asking(self):
        self.write("README.md", "hello again\n")
        self.commit("docs")
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("not placed: README.md", r.stdout)
        self.assertNotIn("created after the copy", r.stdout, "README.md existed when the copy was taken")
        self.assertEqual(self.calls(r.stdout), [])

    def test_a_file_created_after_the_copy_is_flagged_and_map_places_it(self):
        self.write("src/c.rs", "fn c() {}\n")
        self.commit("add c")
        r = self.run_tool()
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("not placed: src/c.rs  (created after the copy", r.stdout)
        r = self.run_tool("--map", "src/c.rs=art:c")
        self.assertEqual(r.returncode, 2, r.stdout)
        self.assertEqual(self.calls(r.stdout)[0]["observed"][0]["artifact_id"], "art:c")

    def test_a_local_export_adds_placements(self):
        self.write("src/c.rs", "fn c() {}\n")
        self.commit("add c")
        export = self.tmp / "export.json"
        export.write_text(json.dumps({"graph_id": "reflow2", "edges": [], "nodes": [
            {"node_id": "art:c", "node_type": "Artifact", "properties": {"location": "./src/c.rs"}}]}))
        r = self.run_tool("--export", str(export), "--request-out", str(self.tmp / "req.json"))
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIn("the local export", r.stdout)
        req = json.loads((self.tmp / "req.json").read_text())
        self.assertEqual(req[0]["observed"][0]["artifact_id"], "art:c")

    def test_batches_split_the_call_and_replies_pool(self):
        self.write("src/a.rs", "fn a() { 1 }\n")
        self.write("src/b.rs", "fn b() { 2 }\n")
        self.commit("change a and b")
        r = self.run_tool("--batch", "1")
        self.assertEqual(len(self.calls(r.stdout)), 2, r.stdout)
        one = self.reply("1.json", {"findings": [], "unchanged": 1})
        two = self.reply("2.json", {"findings": [], "unchanged": 1})
        self.assertEqual(self.run_tool("--batch", "1", "--reply", one, "--reply", two).returncode, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
