---
name: sync-taskmate-upstream
description: Use when a new stable tempus2016/taskmate release is available and a customized TaskMate fork or its Docker-based Home Assistant installation on EC2 needs updating through AWS Systems Manager.
---

# Sync TaskMate Upstream

Deploy the reviewed fork commit, not upstream's ZIP. Preserve the fork's changes, the user's local work, and Home Assistant's configuration and data.

| Checkpoint | Evidence required before continuing |
| --- | --- |
| Sync | Fork tip and upstream release commit are both ancestors of the result. |
| Ship | Tests and review cover the exact commit to deploy; the fork remote reports that commit on the intended branch. |
| Deploy | Home Assistant is running, the TaskMate manifest has the expected version, and live assets match the reviewed build. |

## Sync and review

1. Check `git status --short --branch`, remotes, and local versus remote branch tips. Verify `upstream` is `tempus2016/taskmate` and `origin` is the fork. If the local and remote fork tips differ, account for both before choosing a base. Use a separate worktree so unrelated tracked or untracked changes stay untouched.
2. Fetch the exact stable release tag, not upstream `main`. Read its release notes for Home Assistant requirements and data migrations. The following example assumes `origin/main` is the verified fork tip and `sync_dir` names an unused worktree path:

   ```sh
   tag=$(gh release view --repo tempus2016/taskmate --json tagName --jq .tagName) &&
     git fetch --no-tags upstream tag "$tag" &&
     release=$(git rev-parse "$tag^{commit}") &&
     git fetch origin main &&
     git worktree add --detach "$sync_dir" origin/main
   ```

   In that worktree, record the original fork tip. If it already contains `$release`, skip the merge. Otherwise run `git merge --no-ff --no-commit "$release"`.
3. Resolve translation conflicts in the flat sources under `custom_components/taskmate/www/locales/`, keeping intentional changes from both parents. The one-line `<lang>/panel.json` files are generated: run `python3 scripts/split_locales.py` and stage the resolved sources and bundles. Confirm no unmerged paths remain. Run `python3 scripts/split_locales.py --check` and `python3 scripts/check_translations.py`.
4. Run the repo's Python and frontend tests, lint, and data checks using the versions in the CI workflows. Run the requested review (for example, `review-until-ship`) on the candidate merge, fix blockers, and retest. Stage and commit the reviewed changes. Verify the final commit matches the reviewed and tested tree and contains both histories with `git merge-base --is-ancestor`. Publish it to the fork without force-pushing; use its PR process if required. Do not publish an upstream tag or GitHub release as a side effect of syncing `main`.

## Build and deploy

1. Record the full reviewed SHA. Build from a clean export of that SHA. The payload is `custom_components/taskmate/` plus its generated `www/manual/manual.json` and `manual.json.gz`. Use the Python version in `.github/workflows/release-zip.yml`, install `requirements-docs.txt` with `--require-hashes` in an isolated environment, and run `scripts/build_manual.py`. Verify the manifest and manual versions, compare decompressed gzip to the JSON, and record SHA-256 digests of the component source files, panel JS, a panel locale bundle, and the manual.
2. In an authenticated shell where the user has exported `HA_EC2_INSTANCE_ID`, connect with `aws ssm start-session --target "${HA_EC2_INSTANCE_ID:?Set HA_EC2_INSTANCE_ID in your shell}"`. Verify the intended AWS account and region. Use `docker ps` and `docker inspect` to identify the running Home Assistant container and the host mount for `/config`. Confirm its current TaskMate version and baseline HTTP response. If the component is a symlink or managed checkout, follow its existing deployment mechanism rather than replacing it.
3. Stage outside the active component. If the public fork is reachable from EC2, fetch its archive by the full reviewed SHA from `https://codeload.github.com/<fork-owner>/taskmate/tar.gz/<full-sha>` and verify the component file hashes against the local export. Build the manual in the staging area and compare its JSON hash with the local build. When the host lacks `venv` or the required Python version, use a temporary Docker container with a verified local image that has the required Python, such as the running Home Assistant image if its Python matches. Mount only the staging directory and install the hash-pinned dependencies there. Alternatively, transfer the already verified artifact using the user's approved method. For multi-step commands, use SSM Run Command (`AWS-RunShellScript`) on that single target and check `get-command-invocation` for `Success`; opening a session or receiving a command ID is not proof of execution.
4. Stage the replacement and choose a rollback location on the same filesystem as the active installation, so each move is a rename rather than a copy and delete. Keep the backup outside the component discovery directory. Preserve ownership and permissions, and swap only `custom_components/taskmate`. Restart the existing Home Assistant container; do not change its image, configuration, or `.storage`. If release notes indicate a data migration that makes code-only rollback unsafe, establish a compatible recovery path before activation.
5. Wait for Home Assistant to respond. Confirm the container is running and the installed manifest is the expected version. Compare the served bytes from `/taskmate/taskmate-panel.js`, a `/taskmate/locales/<lang>/panel.json` bundle, and `/taskmate/manual/manual.json` against the reviewed SHA-256 digests. If any check fails after the readiness window, restore the previous component, restart, and verify recovery. On success, remove temporary staging and retain the rollback copy.

## Common mistakes

- **Both panel bundles look like complete JSON:** neither is the combined result. Regenerate them after merging the source locales.
- **The downloaded ZIP has the right version:** upstream's ZIP does not contain fork commits. Compare content against the reviewed fork SHA.
- **The home page returned 200:** that proves Home Assistant is responding, not that it loaded the new TaskMate.
- **Saving the target would speed up next time:** reference `HA_EC2_INSTANCE_ID` by name. Keep its value, AWS credentials, account and network details, host paths, and Home Assistant data out of the public fork.
