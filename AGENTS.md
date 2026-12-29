# Agent rules

This repository is a customized fork of [tempus2016/taskmate](https://github.com/tempus2016/taskmate) (`upstream` remote) and is synced with it regularly.

## Keep native components and cards compatible with upstream

Any change to a native TaskMate component or card (anything under `custom_components/taskmate/` that also exists upstream) must stay compatible with the upstream repository, so future syncs merge cleanly and nothing breaks.

- Keep upstream's markup, CSS, class names, function signatures and file layout. Change only the lines the fork's feature needs; do not refactor, reformat, move or rename upstream code.
- Put fork logic in small, separate functions or files, and call them from upstream code in as few places as possible.
- Reuse upstream's existing styles and translation keys before adding new ones.
- Cover fork behavior with tests, so a sync that drops it fails.
- Before delivering, fetch `upstream` and check:
  - `git diff $(git merge-base HEAD upstream/main) -- <file>` shows only what the fork's feature needs.
  - After committing, `git merge-tree --write-tree --name-only HEAD upstream/main` lists no new conflicts. Conflicts in the generated `www/locales/<lang>/*.json` bundles are expected; regenerate them with `python3 scripts/split_locales.py`.

To sync with upstream, follow `.github/skills/sync-taskmate-upstream/SKILL.md`.
