#!/usr/bin/env python3
"""Before a pull request merges: is every registered file it touched accepted?

    python3 tools/check_touched_files_accepted.py --member reflow2
        # 1. lists what this branch changed against origin/main, hashes each file
        #    as committed, and prints the reconcile_artifacts call to make
    python3 tools/check_touched_files_accepted.py --member reflow2 --reply reply.json
        # 2. reads that call's reply, saved to a file, and gives the verdict

WHY. reflow2's design is hosted on flo2.io, and a pull request records its
ChangeEvent there and accepts the new checksum of every registered file it
touched. Nothing checks that before merge: CI has no flo2.io credentials and no
copy of the design (it retired on 2026-10-30), and the hosted server cannot
measure files. So a file left unaccepted is found only by the nightly read of
main on flo2.io's box. On 2026-11-28 that read found 57, left by nine merged
pull requests that had recorded their changes but not accepted every file.

WHAT IT CAN AND CANNOT REACH. reflow2's own client cannot sign in to flo2.io yet,
so this tool cannot ask the design itself. Your MCP session can. So the tool
does everything but the asking, and the session asks once:

- what changed: `git diff --no-renames` from the merge-base with origin/main to
  HEAD (or `--range A..B`). Each file is hashed AS COMMITTED at the range's end
  (sha256 of the blob), because that is what merges; an uncommitted edit is not.
- which of those files are registered: by `location`, read from a COPY of the
  design. The copy always includes the item layout last committed here (the
  parent of the commit that retired it, found in git history: no network, no
  credentials), plus a local export if you have one (`--export`, or the
  git-ignored docs/design/reflow2/), plus `--map PATH=ART_ID`. The copy only
  places files; it never judges them, because its checksums are older than
  this branch's own acceptances.
- whether each is accepted: the LIVE design says, in one read-only
  `reconcile_artifacts` call with `observed` (record_events false, so nothing is
  written). Pass its reply back with `--reply`; the tool checks the reply
  answers exactly what was asked, for exactly the content hashed.

A file the copy cannot place is listed, not judged. One created after the
committed copy may be registered since; give its id with `--map`. The nightly
read stays the backstop for those, and for a merge that combines two branches'
edits of one file: run this last, after merging main into your branch.

Exit codes: 0 every registered file the branch touched is accepted (or it
touched none) · 1 at least one is not, each named · 2 no verdict (no reply yet,
in which case the call to make is printed, or the reply does not answer what
was asked).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import design_io  # noqa: E402  (the one reader of a saved design, either form)

# A finding of one of these kinds means the live design did NOT accept the file.
# `expected_absence` is a registered file that is gone with a decision retiring
# it, which is what a deletion should leave.
PASSING_KINDS = {"expected_absence"}


def die(msg: str) -> None:
    print(f"check_touched_files_accepted: {msg}", file=sys.stderr)
    sys.exit(2)


def git(args: list[str], cwd: str, binary: bool = False):
    try:
        out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout if binary else out.stdout.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# What the branch changed, as committed
# ---------------------------------------------------------------------------


def touched(top: str, rng: str | None, base_ref: str) -> tuple[dict[str, str | None], str, str]:
    """`{path: "sha256:<hex>" or None when deleted}`, the range's end commit,
    and a sentence saying what was compared."""
    if rng:
        base, _, head = rng.partition("..")
        if not base:
            die(f"--range needs a base: `A..B` or `A..` (got {rng!r})")
        head = head or "HEAD"
        said = f"{base}..{head}"
    else:
        head = "HEAD"
        mb = git(["merge-base", "HEAD", base_ref], top)
        if not mb:
            die(f"no merge-base with {base_ref}: fetch it, or pass --range A..B")
        base = mb.strip()
        said = f"HEAD against its merge-base with {base_ref} ({base[:9]})"
    end = git(["rev-parse", "--verify", f"{head}^{{commit}}"], top)
    if not end:
        die(f"{head} is not a commit")
    end = end.strip()
    status = git(["diff", "--no-renames", "--name-status", base, end], top)
    if status is None:
        die(f"git diff {base} {end} failed")
    out: dict[str, str | None] = {}
    for line in status.splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        path = os.path.normpath(cols[-1])
        if cols[0].startswith("D"):
            out[path] = None
            continue
        blob = git(["cat-file", "blob", f"{end}:{cols[-1]}"], top, binary=True)
        if blob is None:
            die(f"could not read {cols[-1]} at {end[:9]}")
        out[path] = "sha256:" + hashlib.sha256(blob).hexdigest()
    return out, end, said


# ---------------------------------------------------------------------------
# Which of them the design registers (the copy places files; it never judges)
# ---------------------------------------------------------------------------


def committed_copy(top: str) -> tuple[list[dict], str | None, str | None]:
    """The Artifact nodes of the item layout last committed at
    docs/design/reflow2/, read from git history, and where they came from."""
    rel = design_io.ITEMS_REL.replace(os.sep, "/")
    gone = git(["log", "-1", "--diff-filter=D", "--format=%H %cs", "--",
                f"{rel}/{design_io.DESIGN_FILE}"], top)
    rev = f"{gone.split()[0]}^" if gone and gone.strip() else "HEAD"
    listing = git(["ls-tree", "-r", "--name-only", rev, "--", f"{rel}/nodes/Artifact/"], top)
    if not listing:
        return [], None, None
    rels = [n[len(rel) + 1:] for n in listing.splitlines() if n.endswith(".json")]
    items = design_io.items_at(top, rev, rel, rels)
    when = f", the parent of {gone.split()[0][:9]} ({gone.split()[1]}) that retired it" if gone and gone.strip() else ""
    return [it.body for it in items.values()], rev, f"the item layout last committed{when}"


def artifact_index(nodes: list[dict]) -> dict[str, set[str]]:
    """`location -> {artifact ids}` for every Artifact naming a repo-relative file."""
    out: dict[str, set[str]] = {}
    for n in nodes:
        if n.get("node_type") != "Artifact":
            continue
        loc = (n.get("properties") or {}).get("location")
        if not isinstance(loc, str) or not loc or "://" in loc or os.path.isabs(loc):
            continue
        out.setdefault(os.path.normpath(loc), set()).add(n["node_id"])
    return out


def build_index(top: str, export: str | None, maps: list[str]) -> tuple[dict[str, set[str]], list[str], str | None]:
    index: dict[str, set[str]] = {}
    sources: list[str] = []
    nodes, copy_rev, said = committed_copy(top)
    for loc, ids in artifact_index(nodes).items():
        index.setdefault(loc, set()).update(ids)
    if said:
        sources.append(f"{said} ({len(nodes)} artifacts)")
    path = export or design_io.default_export(top)
    if export or os.path.exists(path):
        try:
            doc = design_io.load_design(path)
        except (OSError, ValueError) as e:
            die(f"could not read the export {path}: {e}")
        art = [n for n in doc.get("nodes", []) if n.get("node_type") == "Artifact"]
        for loc, ids in artifact_index(art).items():
            index.setdefault(loc, set()).update(ids)
        sources.append(f"the local export {os.path.relpath(path, top)} ({len(art)} artifacts)")
    for m in maps:
        p, sep, aid = m.partition("=")
        if not sep or not p or not aid:
            die(f"--map takes PATH=ART_ID (got {m!r})")
        index.setdefault(os.path.normpath(p), set()).add(aid)
    if maps:
        sources.append(f"--map ({len(maps)})")
    if not sources:
        die("no copy of the design to place files with: no committed item layout in "
            "this repository's history, and no --export")
    return index, sources, copy_rev


# ---------------------------------------------------------------------------
# The live design's answer
# ---------------------------------------------------------------------------


def request(observed: list[dict], member: str | None, batch: int) -> list[dict]:
    calls = []
    for i in range(0, len(observed), batch):
        args: dict = {"observed": observed[i:i + batch], "record_events": False}
        if member:
            args["member"] = member
        calls.append(args)
    return calls


def read_reply(path: str) -> list[dict]:
    """A reply as the tool returned it, or wrapped as an MCP result; a JSON list
    of several replies is accepted too."""
    try:
        raw = sys.stdin.read() if path == "-" else pathlib.Path(path).read_text(encoding="utf-8")
        doc = json.loads(raw)
    except (OSError, ValueError) as e:
        die(f"could not read the reply {path}: {e}")
    docs = doc if isinstance(doc, list) else [doc]
    out = []
    for d in docs:
        if isinstance(d, dict) and "structuredContent" in d:
            d = d["structuredContent"]
        elif isinstance(d, dict) and "findings" not in d and isinstance(d.get("content"), list):
            d = json.loads(d["content"][0]["text"])
        if not isinstance(d, dict) or "findings" not in d or "unchanged" not in d:
            die(f"{path} is not a reconcile_artifacts reply (no `findings` and `unchanged`)")
        out.append(d)
    return out


def bare(aid: str, asked: set[str]) -> str | None:
    """The asked id a reply's id names; through a hub it carries '<graph_id>:'."""
    if aid in asked:
        return aid
    for a in asked:
        if aid.endswith(":" + a):
            return a
    return None


def judge(observed: list[dict], replies: list[dict]) -> tuple[dict[str, dict], list[str]]:
    """`{artifact_id: finding}` for every asked artifact the live design did not
    accept, and the reasons the replies cannot be trusted as an answer."""
    asked = {o["artifact_id"]: o for o in observed}
    failed: dict[str, dict] = {}
    passed = 0
    problems: list[str] = []
    for r in replies:
        passed += int(r.get("unchanged") or 0)
        for f in r.get("findings") or []:
            aid = bare(str(f.get("artifact_id", "")), set(asked))
            if aid is None:
                problems.append(f"the reply names {f.get('artifact_id')}, which was not asked about")
                continue
            sent = asked[aid].get("checksum")
            if f.get("observed_checksum") != sent:
                problems.append(f"the reply for {aid} is about content {f.get('observed_checksum')}, "
                                f"not the {sent} hashed now: ask again")
            if f.get("kind") in PASSING_KINDS:
                passed += 1
            else:
                failed[aid] = f
    if passed + len(failed) != len(asked):
        problems.append(f"{len(asked)} artifacts were asked about and the reply accounts for "
                        f"{passed + len(failed)} ({passed} accepted, {len(failed)} not): it was cut "
                        f"or is for another request; ask again, with a smaller --batch")
    return failed, problems


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    ap.add_argument("--root", default=".", help="inside the git checkout to check (default .)")
    ap.add_argument("--base", default="origin/main", help="what the branch merges into (default origin/main)")
    ap.add_argument("--range", default=None, help="compare A..B instead of HEAD against its merge-base")
    ap.add_argument("--export", default=None, help="a local export of the design, either form, to place files with")
    ap.add_argument("--map", action="append", default=[], metavar="PATH=ART_ID",
                    help="a registered file the copy does not place (repeatable)")
    ap.add_argument("--member", default=None,
                    help="through a hub's address: the design's graph_id, added to the call (reflow2)")
    ap.add_argument("--batch", type=int, default=40, help="artifacts per reconcile_artifacts call (default 40)")
    ap.add_argument("--reply", action="append", default=[], metavar="FILE",
                    help="the reply of each call, saved as JSON ('-' reads stdin)")
    ap.add_argument("--request-out", default=None, metavar="FILE",
                    help="also write the call(s) to make as a JSON list")
    a = ap.parse_args()

    top = git(["rev-parse", "--show-toplevel"], a.root)
    if not top:
        die(f"{a.root} is not inside a git working tree")
    top = top.strip()

    files, end, said = touched(top, a.range, a.base)
    index, sources, copy_rev = build_index(top, a.export, a.map)

    observed: list[dict] = []
    where: dict[str, str] = {}
    unplaced: list[str] = []
    for path, checksum in sorted(files.items()):
        ids = index.get(path)
        if not ids:
            unplaced.append(path)
            continue
        for aid in sorted(ids):
            o: dict = {"artifact_id": aid, "present": checksum is not None}
            if checksum is not None:
                o["checksum"] = checksum
            observed.append(o)
            where[aid] = path

    print(f"Compared: {said}, hashed as committed at {end[:9]}.")
    print(f"Placed with: {'; '.join(sources)}.")
    print(f"{len(files)} file(s) changed: {len(set(where.values()))} registered "
          f"({len(observed)} artifact(s)), {len(unplaced)} the copy does not place.")
    if unplaced:
        new = set()
        if copy_rev:
            for p in unplaced:
                if git(["cat-file", "-e", f"{copy_rev}:{p}"], top) is None:
                    new.add(p)
        for p in unplaced:
            note = "  (created after the copy: if it is registered, pass --map PATH=ART_ID)" if p in new else ""
            print(f"  not placed: {p}{note}")

    if not observed:
        print("OK: this change touches no file the design registers.")
        return 0

    calls = request(observed, a.member, max(1, a.batch))
    if a.request_out:
        pathlib.Path(a.request_out).write_text(json.dumps(calls, indent=1) + "\n", encoding="utf-8")

    if not a.reply:
        print()
        print(f"NO VERDICT YET: ask the live design. Call reconcile_artifacts with these arguments "
              f"({len(calls)} call(s); read-only, nothing is recorded), save each reply as JSON, "
              f"and run this again with --reply FILE for each:")
        for c in calls:
            print(json.dumps(c, separators=(",", ":")))
        return 2

    replies: list[dict] = []
    for r in a.reply:
        replies.extend(read_reply(r))
    failed, problems = judge(observed, replies)
    if problems:
        for p in problems:
            print(f"NO VERDICT: {p}")
        return 2
    if failed:
        print(f"FAIL: {len(failed)} registered file(s) this change touched are not accepted by the live design:")
        for aid, f in sorted(failed.items(), key=lambda kv: where[kv[0]]):
            print(f"  {where[aid]}  {aid}  {f.get('kind')}")
        print("Accept each against the change that moved it (add_change_event `checksums`, or "
              "set_artifact_checksums), or retire the record of a file deleted on purpose; then run this again.")
        return 1
    print(f"OK: the live design accepts all {len(observed)} registered artifact(s) this change touched.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
