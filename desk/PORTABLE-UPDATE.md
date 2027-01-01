# Switching desktop versions in Hélène 4.0

Quit Hélène completely. Extract the whole ZIP into a new, empty folder outside
`~/Helene` and open its native launcher. The runtime, application, agent code
and packaged assets come from that extraction. You can move the folder or
remove it when the application is closed. Keep your own changes to program
files before deleting a folder: they belong to that particular copy of the code.

To go back, quit and launch another **compatible 4.x** extraction. You don't
need the newer one to start successfully or to have a functioning updater.
A change of code does not restore an older copy of your messages, undo an
external action or make an incompatible data format readable. Don't use 3.x
as a rollback for 4.x: it doesn't know this desktop layout. Don't run two
versions against the same profile at once. A session continuing in the
background still owns its profile even if the window isn't visible.

## Which ZIP to use

For manual installation, download the `Portable-` ZIP for your platform. For
example, `Portable-Helene-4.0.4.zip` on Windows contains
`Helene 4.0.4/helene.exe`. The matching `Helene-4.0.4.zip` is the same build
with the folder name `Helene/` required by older updaters. You need only one.
The built-in updater can put the program in `Helene 4.0.4/Helene/` instead.

The launcher uses the preparation panel from first setup. It shows the check for previous installations and the connection
to the selected agent's memory. It does not scan your downloads to erase other
versions. The memory upgrade has its own progress indicator in the main window.

## What to keep

Back up the whole `Helene` folder in your user profile, not just its SQLite
file. On Windows this is `%USERPROFILE%\Helene`. A new desktop uses `data/`
for the main agent, `agents/` for additional homes and `desktop/` for the
roster, settings, drafts, component choices and transfer records. An older
Linux or macOS main agent may have `memory/` directly under `~/Helene`.
Imported and returned data can also live below `desktop/`. Do not publish
these folders: they may contain credentials, private messages and attachments.
Stop all writers before making a manual copy. See [Life and transfers](docs/SQL-AND-RETURNS.md).

## The one-time transition from 3.10

A clean 3.10 ZIP could run a private work copy under `~/.praxis-desktop`.
If the old updater stages 4.0 there, preparation copies the new program to
its own folder in Downloads, checks the copy and restarts automatically from
there. A folder already in use is not overwritten. Allow free space for the
new extraction. You can also close 3.10 and open a fresh 4.0 ZIP directly.

Before the agent starts, Hélène imports the recognized installation's state.
It checks the saved files before removing the old private copy. Changed
source and unrecognized files are kept for inspection under
`~/Helene/desktop/.helene/legacy-3.10/`; these are not another installation.
A manual fresh launch runs the new distribution, not the saved changes.
Do not launch the 3.10 ZIP again or follow old shortcuts after this step.

If power is lost during cleanup, reopen the new visible copy in Downloads or
a fresh 4.0 extraction. Do not delete the hidden folder yourself. If multiple
installations or conflicting profiles are found, the old location cannot be
identified, or another process is still using it, the transition can stop.
Keep both locations and the error message. Don't overwrite a configured 3.9
or older folder: it may hold settings and entire additional profiles.

If you used **Connect** on Linux or macOS to select data outside `~/Helene`,
keep that location and the old app. Back up or export the agent there before
upgrading. A custom external location must be migrated into the user profile;
4.0 does not silently move it or treat it as an empty home. For a 3.9 agent
whose first creation is still pending, finish creation in 3.9 before switching.

If the main agent is remote and a second one is local, the 3.10 updater may
not be able to reconcile code for the local agent. Choose clean code or open
a fresh ZIP. Save any local code edits you need before switching.

An exported agent includes its private Git history. New all-agent backups
are kept outside individual agent homes. Excluding an existing ZIP from a
file listing does not remove older copies already committed to that history.
Check it before sharing an export or sending a profile to a server.

## In-app Update

For a 4.x to 4.x update the old application prepares a new visible folder.
Choose clean code for the published version, or preserve to reconcile authored
changes with the incoming source and review the result. The application does
not move the roster to the new extraction. If startup isn't confirmed, check
whether a session is already running before trying another copy.

On Windows, the incoming 4.0.4 helper waits for a successful startup before
updating existing `.lnk` files directly on your desktop and in your personal
Start menu. It matches the old `helene.exe`, not the shortcut name. A working
directory or icon inside the old copy follows the program. Sign-in startup is
managed separately. Check pinned, shared or other custom launchers yourself.

Only the copy used to start the update is eligible for removal. For 4.0.4
that means a published Windows 4.0.0–4.0.3 installation with its standard
folder name (`Helene` or the versioned folder). Hélène compares
its file inventory with the Windows release and checks the contents on disk.
Local edits, extra files or an uncertain shortcut transfer keep the previous
copy. If cleanup was interrupted, use the new application, not the leftovers.
For rollback, download another compatible version. Opening a separate ZIP,
restoring upstream code or reopening the program does not repeat this cleanup.

Returned profiles marked `return_pending` retain their launch hold. Resume
only after checking the returned profile. Global Stop retains its separate
acknowledgement. Moving a profile can change a window's owner binding; for an
uncertain report use **Check archive** in the original profile. A match isn't
proof of readership. A missing match is not permission to resend.
