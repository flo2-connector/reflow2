### Added

- **A pull request can check, before it merges, that every registered file it
  touched is accepted by the design.** `tools/check_touched_files_accepted.py`
  lists what the branch changed against `origin/main`, hashes each file as
  committed, places it by `location` from the design copy last committed in
  git history (plus a local export or `--map`), and prints one read-only
  `reconcile_artifacts` call. Make it in your MCP session, save the reply, and
  run the tool again with `--reply FILE`: exit 1 names each file the live design
  has not accepted, and a reply that does not answer exactly what was asked is
  no verdict, never a pass. On 2026-11-28 the nightly read of main found 57
  such files from nine merged pull requests. **What to do:** run it last, after
  merging main into your branch, and accept what it names before merging.
