---
description: Where agents put temporary scripts and outputs.
---

Use a gitignored scratch directory instead of `/tmp` for throwaway scripts and intermediate outputs, so file access needs a single, stable permission grant.

- *Location.* `scratch/` at the root of the primary checkout, which is gitignored, so nothing there can be staged. Create the directory when first needed. 
- *Worktrees have no `scratch/`.* Refer to the primary checkout's directory from a worktree (`../../scratch/`). Never create a `scratch/` or `data/` in a worktree.
- *Running scripts.* From the primary checkout's root: `uv run python scratch/<name>.py`, so the project's dependencies resolve.
- *Real data stays here.* Outputs derived from project data belong in `scratch/`, never in tracked files, commits, PRs or issues.
- *Clean up.* Remove scripts and outputs you no longer need with named `rm` calls (no `-f`, no `-r`; use `rmdir` for empty directories). Keep outputs the owner asked for.
- *Promote what's reusable.* A script worth keeping becomes tracked code with tests in a branch and PR, not a file left in scratch.
- *Not for tracked work.* Source, tests, docs and PR bodies belong in the worktree for the branch, not in scratch.
