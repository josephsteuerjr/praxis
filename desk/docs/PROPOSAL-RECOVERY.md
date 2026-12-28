# Self-change checks and recovery

These controls concern the selected agent's **Git-managed source directory** (`code`), not its data directory (`tree`). A profile can have a personal Git repository for its memories without having one for its code. A missing source repository is not initialized implicitly. Use the normal application updater for a packaged source update; its battery and review policy are separate.

## Proposal

1. Edit the proposal worktree and inspect its diff. Submit with the author's own review. An independent `coding_review` is optional. If available, include its `review_task_id` and `review_id`. A current proposal review freezes the integrated diff and related source files. A legacy selected-file verdict is retained as `files_only`, not as a verdict on this integration. Informal `reviewer` text is retained as such. Neither BLOCKED nor a missing critic silently changes the ordinary author's authority.
2. Before submitting, call `proposal(action="test", id="…")` to start or observe the check on the **integrated tree**. Repeat `proposal(action="test", id="…")` on the same draft to see the result. If the draft has changed, this may start a new check. A disposable checkout and temporary home keep the normal profile separate. The mixed runner accounts for unittest and pytest together. It runs as the local user; this is not OS isolation against hostile test code. On divergent histories Git must support `merge-tree --write-tree`.

   `submit` never starts that check. It uses matching evidence or requests an explicit choice. Set `skip_tests=true` only to deliberately omit an unstarted check. The receipt says skipped, never passed. Skipping cannot hide a prior failed or unresolved attempt. Retain the author's own review either way. This choice does not apply to application updates.
3. Use a fresh submit to apply. Replaying an old call only returns its own receipt. A changed source or target requires a new check. An explicit `override_reason` can explain actual test failures, never a timeout, unknown result, incomplete discovery, all skipped tests or a damaged receipt. The runner never launches a second copy for the same verification ID. Inspect `memory/.state/selfdev/checks/<id>/` for the request, command custody, log and result. An interrupted runner can leave an unknown attempt. Inspect custody before retrying with a new revision. The merge request and resulting commit live in `memory/proposals.json`. A restart request is not evidence that the new code has started.

## Failed startup

The Python desktop supervisor records an unexpected runner exit during the `code` phase in that profile's `memory/.state/proposal-recovery.json`. Check the runner log for the cause: besides imports, this phase includes configuration and startup work. A clean Git revision seen before and after a previous startup that reached the `ready` phase can be offered as a recovery candidate. The runner compares its chosen source with the profile and checks where the imported core modules came from. A normal restart, busy-profile refusal, unrelated agent or missing record supplies no such evidence. A newer startup invalidates the old offer. The phase marker is not a live service health check.

From the application's `app` directory, using its Python interpreter and Git on PATH, inspect the record:

```text
python -I -B recover_core.py --config <profile-config> --tree <profile-data>
```

Stop the affected agent, inspect the record again, and verify the profile, source path and **full** `previous_ready` commit ID against your own records. Use only a trusted local Git setup and repository. Choose an **unused directory in a private parent outside both source and data**. The copy includes Git history, which may contain private information.

```text
python -I -B recover_core.py --config <profile-config> --tree <profile-data> --prepare <previous_ready> --destination <new-directory>
```

`prepared` means a detached local copy with the requested revision, without importing its Python code. Keep the original source and data. Inspect the prepared code and any newer edits before selecting a source for that profile. If the result is `unavailable` or `no_previous_revision`, use a known backup or the application recovery path; there is no inferred working version.

### Optional import check

Only if you trust the exact revision to run as your OS user, add `--check-imports` to preparation. If you already made an inspection copy, choose a **second new directory**. The command never runs an existing or edited destination.

```text
python -I -B recover_core.py --config <profile-config> --tree <profile-data> --prepare <previous_ready> --destination <another-new-directory> --check-imports
```

The check starts a fresh Python process with a disposable test home beside the copy, no profile config, no inherited provider keys and a 120-second timeout. It imports `logsink`, `agent` and `memory_life` from the new checkout. This is not OS isolation: imported code can still access files or the network. A local recovery record is not a trust decision. No command selects the copy for the profile, starts the agent, resets the source repository or deletes drafts.

* `imports_passed` (exit 0) confirms only these imports with this interpreter and test environment. It does not certify a full startup, data migration or service readiness.
* `import_failed` (exit 1) identifies the attempted module and exception class. Check the revision and installed dependencies. Raw output from imports is not forwarded.
* `imports_unconfirmed` or `recovery_unconfirmed` (exit 1) means no usable proof, for example after a timeout, an early clean exit without the completion record, a changed startup or an incomplete checkout. Inspect any copy left behind; do not assume success or overwrite it on retry.
