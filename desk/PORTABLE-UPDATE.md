# Portable Python lifecycle — release ZIPs from 3.10

Open the native launcher in a **fresh, complete** extraction. The first launch
copies the package once to a writable installation in the user's home, under
`.praxis-desktop/<target>/` (Linux adds `-debian` or `-fedora` to the target).
Allow space for a full second copy. The relative `program` field in `active.json`
selects the working generation. The original extraction is disposable after a
successful start. An ordinary launch from **another clean ZIP** on the same
target reopens this generation; it does not install an upgrade or downgrade.
Use Update to change versions. If interrupted during the first copy, reopen the
ZIP. Incomplete copies cannot be selected as working generations.

Do not delete the private installation: it contains settings, drafts, the agent
roster, pending creation files and authored changes. Back it up alongside your
profiles, including any independently selected data directories. Default primary
data: `%USERPROFILE%/Helene/data` on Windows and `~/Helene` on macOS and Linux.

This changes the original October 2026 rule that **the extraction itself** was
the running program. Already configured installations and staged updates keep
their existing lifecycle. Do not unpack over them or discard them as if they were
new ZIPs. On first adoption from an identified prior Python installation the
program starts with upstream code, not a merge, and keeps the previous folder;
do not launch that former copy after the handoff. To carry authored changes
forward, start Update from the old working installation instead. Legacy native
installations without a receipt follow the first-start migration policy.

Source reconciliation is available only through Update in the running old
application. That old agent owns the work: compare Git base, authored source
and incoming upstream in a temporary third tree; resolve conflicts; run the
required tests and independent review; apply the accepted diff to the new
upstream folder. The incoming agent does not resolve its own admission.

Restart into that new folder, rather than overlaying the old application.
Retain the old folder and temporary work until five continuous minutes of
confirmed operation by the admitted new tree. A living launcher, an elapsed
wall timer or an open window alone is not proof. A failure or generation
change invalidates the observation interval. Cleanup belongs only to this
explicit in-app update and removes its old application and temporary work.
Manual launches from a disposable seed do not acquire that cleanup authority.

Implementation status is recorded in the task checkpoint; this document is
the accepted contract and does not itself assert qualification.

## Actual recovery boundaries (December 2026)

The five-minute trial above describes `portable_switch`, not every updater.
`clean_update` retires the old program after startup acknowledgement and
data separation. Until that acknowledgement, a failed launch can move the
relocated data back after the new process is stopped. After acknowledgement,
cleanup can be incomplete: do not run the previous program from leftovers.
Check `python-migration.json` for `startup_proof`, `cleanup_errors` and
`retirement.old_folder_removed`. A missing value does not mean removal.
`python_source_updater` can instead apply an in-place overlay; its recovery
journal is not a backup. It can restore the old program before startup commit
and retire unchanged previous files after commit. Neither path promises to
undo changes to live memory. Back up the profile before changing versions.

Returned profiles marked `return_pending` retain their launch hold. Migration
checks their server-stop receipts and data rather than waiting for nonexistent
channels. Other active profiles must still prove readiness. Resume only after
checking the returned profile. If all profiles are pending, a migration cannot
claim active readiness. Global Stop retains its separate acknowledgement.

Moving `helene.json` can change the local owner binding even without an owner
edit. Existing window commitments are then hidden, not adopted. Do not run
both copies. Check the original profile and chat. For an uncertain report in
the original profile, **Check archive** reads the task revision and exact
message receipt (up to 32 MiB of archive). A match is not proof of readership;
no match is not permission to resend. The button never edits or sends.
