# Hélène

[Source map](desk/resources/HELENE-MAP.md) · [Build a release](release/README.md)

**Download, extract, open.** Python and the ready runtime are bundled; you do not
need Git, a compiler or a separate Python installation to start.

[**Download Hélène for your platform**](https://github.com/josephsteuerjr/praxis/releases/latest)

| Platform | Archive | Open after extracting |
| --- | --- | --- |
| Windows x64 | `Portable-Helene-4.0.4.zip` | `helene.exe` |
| macOS on Apple silicon | `Portable-Helene-4.0.4-macos-arm64.zip` | `Helene.app` |
| macOS on Intel | `Portable-Helene-4.0.4-macos-x86_64.zip` | `Helene.app` |
| Debian/Ubuntu x86_64 | `Portable-Helene-4.0.4-linux-x86_64.zip` | `./helene` |
| Fedora x86_64 | `Portable-Helene-4.0.4-fedora-x86_64.zip` | `./helene` |

For a manual download, choose **one** `Portable-` ZIP. Extract it and open the
launcher in `Helene 4.0.4`. The matching desktop ZIP without `Portable-` is for
the built-in updater. It contains the same program in a folder named `Helene`.

The launcher shows startup progress in the same style as setup.
The first window helps you create an agent or connect your existing data. A new
agent can start with the Hélène constitution or your own editable text or file.
Extract the ZIP into a **new, empty folder**, not over a configured installation.
Choose your model provider in setup. Voice is optional.
`SHA256SUMS` lists checksums; download the application archive for your system.

Hélène is a desktop home for agents with their own character, lasting memory,
settings and working files. Talk in the desktop window, connect Telegram, or use
a paired phone and web interface while the host is online. Powered by Praxis.

## Desktop 4.0: the folder you open is the version you run

- **Windows in-app update:** once the new version starts, Hélène redirects
  your desktop and Start menu shortcuts from the old `helene.exe` to the new
  one, even if you renamed them. It removes only the verified, unchanged copy you updated from.
  Other extractions and your profile stay in place.
- **Moving from 3.10?** If the old updater stages 4.0 inside the private
  installation, Hélène moves the program to Downloads and starts it there.
  You can also exit the app and open a fresh extraction. The first launch
  checks the old private working copy before retiring it.
  Keep earlier configured folders until you have checked all your agents.
- Back up **`~/Helene`** (Windows: `%USERPROFILE%\Helene`). It holds the
  roster, settings, drafts and agent data. To switch versions, exit and open
  another compatible 4.x extraction. This does not roll back memory or merge
  local edits to source. See [Portable updates](desk/PORTABLE-UPDATE.md).
- **Life prepares its SQLite index automatically** on the first eligible desktop
  startup, outside an update trial. A red bar shows progress before the agent
  handles messages. Originals are retained. The automatic Life backup is not
  a full profile backup. After migration, use compatible versions only.
  Version 4.0.1 fixes a failed upgrade with older Telegram private messages.
  Leave the memory files in place. Hélène can retry a recognized incomplete
  upgrade automatically. The launcher's memory connection step does not by
  itself mean the upgrade has finished.
- **Moving to a VPS and back:** transfers check the profile before switching
  sides. The server coordinates installation, updates and return. Before
  bringing an agent back, make sure your desktop version is at least as new as
  the server's. After an interruption use the transfer controls rather than
  starting a second copy.
- **Relay 1.6.0 and speech:** the model catalog includes context sizes where
  available. In the desktop window and Telegram Mini App you can opt into Codex
  for transcription, speech synthesis or both. Dictation sends audio through a
  signed-in Relay account. Synthesis sends the provider your text and then the
  generated audio for a transcription check. It also needs the
  [local voice bridge](desk/localharness/codex_bridge/) and a
  separately signed-in Codex CLI.

See the [changelog](desk/CHANGELOG.md) and [memory and transfer guide](desk/docs/SQL-AND-RETURNS.md).

## Reading the source

This branch combines Hélène 4.0.4 with the Praxis cloud snapshot from
31 December 2026 UTC. For the exact sources of the published packages, use
[the v4.0.4 tag](https://github.com/josephsteuerjr/praxis/tree/v4.0.4) or
[the release source ZIP](https://github.com/josephsteuerjr/praxis/releases/download/v4.0.4/Helene-4.0.4-source.zip).

| Path | Source |
| --- | --- |
| [`desk/`](desk/) | Hélène desktop host, lifecycle, installer and interfaces |
| [`desk/praxis-window/`](desk/praxis-window/) | The Praxis window for Windows: Electron shell, its page built from the phone UI kit, an optional proxy route where the server is not reachable directly |
| [`helene/core/`](helene/core/) | Hélène engine adaptations over the shared base |
| [`praxis/`](praxis/) | Cloud engine, [mail bot](praxis/mailroom_bot.py), tools and schemas; [server UI overlay](remote/praxis-atlanta/) |
| [`remote/praxis-desk/`](remote/praxis-desk/) | Praxis server backend, Telegram MiniApp and PWA |
| [`release/`](release/) | Hélène release kit and the [bundled Relay 1.6.0 sources](release/embedded-relay/) |
| [`RELAY-SOURCE.json`](RELAY-SOURCE.json) | [Cloud Relay](praxis/relay/) and voice bridge |

The desktop build starts with `praxis/` and applies `helene/core/` on top.
The shared files in `main` include later cloud changes. See the
[source bindings](SOURCE-SNAPSHOTS.md) for the exact versions.

## Included in 3.8.1

Forge now recognizes an unchanged model after a restart. The bundled host
can time out a slow fallback search. When rebuilding chat history, Hélène
keeps conflicting authorship records without replaying the message.
The Linux checks for self-modification now test the desktop core separately
from server-only features.
[Release notes, update cautions and downloads](https://github.com/josephsteuerjr/praxis/releases/tag/v3.8.1).

## Included in 3.8.0

The agent can resume interrupted work from a saved result. Pausing a task
keeps any promised report on the agenda. When editing its own code, the agent
can test the proposed merge once and reuse that result for the same tree.
[Release notes, update cautions and downloads](https://github.com/josephsteuerjr/praxis/releases/tag/v3.8.0).

## Included in 3.7.2

In a private chat, owners can ask the agent to check memory journals and
preview repairs for simple formatting errors. The agent backs up the original
before applying a repair. Missing messages need separate recovery.
Closing a wake card now frees its rendered steps. Reopen it to see them again.
[Release notes, update cautions and downloads](https://github.com/josephsteuerjr/praxis/releases/tag/v3.7.2).

## Included in 3.7.1

Chat shows what the agent is doing, starting at launch. Settings lets you
resume an interrupted download. After a confirmed update, the main chat and
the agent receive a summary of the 3.7 series. The old updater still chooses
the portable folder name on the way to 3.7.1.
[Release notes, update cautions and downloads](https://github.com/josephsteuerjr/praxis/releases/tag/v3.7.1).

## Included in 3.7.0

Open Work to find a pending request or check whether a reply is still due.
The main chat shows wake history. Hélène can set aside ideas on a personal
desk, revisit a group conversation by message number and coordinate Forge
participants. [Release notes, update cautions and downloads](https://github.com/josephsteuerjr/praxis/releases/tag/v3.7.0).

Back up your data and local edits first. Keep changes asks the agent to
compare local edits with the incoming version. Restore upstream code restores
the original code of the installed version and can remove local edits.

## Included in 3.6.0

Hélène can resume background tasks after a connection failure and bring
late Forge results into the current run. Telegram receipts show partial
delivery of long replies. The desktop keeps the message box visible in
narrow windows. The bundled Relay supports video reading, including optional
follow-up requests for details within a clip.
[Release notes and downloads](https://github.com/josephsteuerjr/praxis/releases/tag/v3.6.0).

## Cloud snapshot, 28 December 2026

Praxis now indexes conversation history in SQLite and keeps archived messages
separate from the current exchange. Reviewers can inspect dependencies of a
change, and the agent can reuse a test run for the same source tree. With
`PRAXIS_WORK_EXIT=decision-v1`, a turn that requires a decision on a work item
cannot end with a note alone. See [source bindings](SOURCE-SNAPSHOTS.md).

## Cloud snapshot, 26 December 2026

The cloud agent can coordinate teams in Forge, revisit work outside Forge and
write its own group summaries. The cloud snapshot and Hélène release do not
share a deployment or a profile. See [source bindings](SOURCE-SNAPSHOTS.md).

## Earlier cloud and window updates

The cloud snapshot keeps the separate Telegram client for the owner's account.
Since the previous binding the engine gained a speed line for relay models with
per-role service tiers, holds the owner conversation while a coding task keeps
focus, settles refused Forge reviews without leaving her turns in doubt, and
routes native images to GLM-5.4 and Kimi effort. The server app reads the task
list faster and serves the read-only journal reader of the desktop window.

The 30 November refresh carries the honest hourly tick and bounded memory-maintenance
wording, the edited-message moderation advisory and the window shell 1.2.3 with
two independently checked proxy roads.

## Included in 3.0.0

One window can work with several profiles: a local agent keeps its turn while you
switch profiles, restart a neighbour or run the main profile on a server. Server
deploy and update take the selected agent's code. On Debian and Fedora the close
button and Alt+F4 fold the window to the taskbar; the session ends in the program
settings. Web search and page reading connect directly by default; network
settings can select a system HTTP/HTTPS proxy or the route used for Telegram and
the Mini App.

## Included in 2.9.2

The Windows installer recognises an existing profile with long LocalAppData paths,
and installation and update were checked as an ordinary user. The desktop app
downloads, verifies and unpacks an update in the background; the "update ready"
notice starts the switch, and background preparation can be turned off. After a
brief Telegram interruption, fresh mentions and replies to the agent's messages can
start a turn again. See the [3.0.0 release notes](https://github.com/josephsteuerjr/praxis/releases/tag/v3.0.0).

## Included in 2.9.0

Open `START-HERE.md` in a desktop or server package to find its editable code map,
source commit and matching source archive. The source archive includes the release
kit for Windows, macOS (Apple silicon and Intel), Debian/Ubuntu, Fedora and the
ARM64 server. The kit restores an exact working copy, builds the selected target
and stages an update channel. Its `ci` command starts all six GitHub jobs together.

## Included in 2.8.14 Beta

The chat window stops springing: status lines, agent replies and a growing
composer no longer bounce the feed you are reading, and token ceilings no
longer strangle reasoning models before their first word. Agents also get a
map of how to change themselves.
See the [2.8.14 release notes](desk/docs/RELEASE-2.8.14.md).

## Included in 2.8.13 Beta

Custody recovery now finishes the job: a successful recover closes the old task
instead of leaving it active, and every recovery answer states the exact next
step in the agent's language.
See the [2.8.13 release notes](desk/docs/RELEASE-2.8.13.md).

## Included in 2.8.12 Beta

Network and proxy now has two steps: where the proxy comes from (Hélène bridges) and who
goes through it, chosen separately for Telegram and the ChatGPT relay.
See the [2.8.12 release notes](desk/docs/RELEASE-2.8.12.md).

## Included in 2.8.11 Beta

The SSH bridge sets up with one button: it saves the connection, takes a free local
port instead of the one Tray Bridge already uses, checks the proxy and only then saves.
See the [2.8.11 release notes](desk/docs/RELEASE-2.8.11.md).

## Included in 2.8.10 Beta

Network settings put Telegram, Mini App, the subscription relay and the SSH bridge
in one place. The relay can verify its saved route to ChatGPT without generation.
See the [2.8.10 release notes](desk/docs/RELEASE-2.8.10.md).

## Included in 2.8.9 Beta

The desktop reduces repeated reads and writes while the window is idle. Context
preparation validates memory timestamps faster and checks exact run manifests.
See the [2.8.9 release notes](desk/docs/RELEASE-2.8.9.md).

## Included in 2.8.8 Beta

The built-in SSH server bridge installs without interrupting the session. Its
setup connects an existing tinyproxy with your SSH key, checks the route and
applies it to the selected agent; relay proxying is a separate choice. Forge
keeps its roster visible around damaged process observations and remembers
card disclosure through reloads. Confirmed Mini App buttons retain their ready
state, uncertain historical actions remain visible for reconciliation, and
Windows edge resizing uses the compatible fixed-edge path while header movement
stays responsive. See the [2.8.8 release notes](desk/docs/RELEASE-2.8.8.md).

Device Stop and its resource owner share one durable cancellation request while
retaining the original channel in audit records. Damaged Forge history has exact
diagnostics and an explicit witness/reboot recovery path on the original Linux
host; corrupted bytes and unknown action outcomes are retained.

## Included in 2.8.7 Beta

The window is smooth again while the agent works: scrolling, typing, animations
and buttons no longer wait behind half-second repaints of the whole window. On
Windows the window follows the cursor when it is moved or resized, like any
other window. See the [release notes](desk/docs/RELEASE-2.8.8.md).

## Included in 2.8.6 Beta

The external desktop supervisor now remains available while the engine prepares
its sandbox or recovers interrupted work. Restart requests are handled by the
process owner, and the window shows the startup phase and elapsed time. Stop
remains available during startup; readiness requires the real engine heartbeat.
See the [release notes](desk/docs/RELEASE-2.8.6.md).

## Included in 2.8.5 Beta

Shell commands no longer stall on the agent's personal Git: at start Hélène removes
owner backups and service files from its history, deletes leftover temporary packs and
turns automatic repacking off, and the snapshot before each command stages only what
changed, never files over 50 MB. Includes the 2.8.3 fixes (maximized window edges,
nested hand calls in Telegram groups, received files with a path and checksum), the
2.8.2 Windows fixes, the 2.8.1 startup hotfix and all 2.8.0 features below.

### Features introduced in 2.8.0

The interface and agent context each support Russian, English, French and Chinese,
with independent settings. Includes resident skills, optional living prose,
Windows MCP, exact program arguments, code navigation and stronger process custody.
The bundled relay can switch ChatGPT subscriptions on quota exhaustion.
The [Latest Beta for all platforms](https://github.com/josephsteuerjr/praxis/releases/tag/v2.8.13) includes the current packages.
On cold macOS and Linux starts, the process guardian now allows up to 60 seconds
for preparation while keeping launch refusal and cleanup on timeout. See the
[changes and qualification limits](desk/docs/RELEASE-2.8.5.md).

## Included in 2.7.2 Beta

Fixes ChatGPT subscription sign-in on the desktop: browser and device-code
logins no longer stop right after they start. See the
[patch and limits](desk/docs/RELEASE-2.7.2.md).

## Included in 2.7.1 Beta

All tool schemas are offered natively. The Context screen adds searchable chats,
local timestamps, snapshot navigation and inspection of recorded tool schemas.
ChatGPT sign-in uses a device code with bundled praxis-relay 1.2.0, including
headless servers. Confirm the code on your phone or computer.
See the [patch and limits](desk/docs/RELEASE-2.7.1.md).

## Included in 2.7.0 Beta

Full server transfer and return, a built-in server bridge, the whole programme in
Telegram, agent reflection and shared owner context. See the
[changes and limits](desk/docs/RELEASE-2.7.0.md).

## Included in 2.6.1 Beta

Windows installation and updates no longer request administrator rights. Protected
old files are retained and reported. See the [correction and limits](desk/docs/RELEASE-2.6.1.md).

## Included in 2.6.0 Beta

Updated hands and action panels, complete phone history, in-app server installation
and updates, a Linux ARM64 server package, non-admin cleanup, and macOS launch recovery.
Read the [beta release notes and limits](desk/docs/RELEASE-2.6.0.md).

## Included in 2.5.3

Lower idle CPU use through corrected inbox wakeups, lighter local session
observation, and adaptive Forge polling. Global hotkeys, voice and task controls
are retained. Read the [2.5.3 hotfix details](desk/docs/RELEASE-2.5.3.md).

## Included in 2.5.2

Scrolling and rubber-band return use the full elapsed frame time. The spring
settings are preserved. Turn details open at their measured content height;
fast reversals and delayed content continue from the visible position.
Reduced-motion preferences remain respected. A separate Intel Mac package includes its own Python runtime;
local Whisper and XTTS are unavailable in that package.

Read the [2.5.2 changes](desk/docs/RELEASE-2.5.2.md).

## Included in 2.5.1

Opening a prepared clean-update folder now resumes the graceful handoff
from the selected previous installation before starting the new application.
Pending data moves complete automatically during normal startup.

Windows updates now handle system shortcuts that have no filesystem target.
Such links stay unowned, allowing retirement of the old program folder to
continue. Actual failed shortcut operations still stop the update with an error.

Read the [2.5.1 correction](desk/docs/RELEASE-2.5.1.md).

## Included in 2.5.0

- Application-owned asynchronous Fish and XTTS voice delivery after one speak call.
- Recording submission on hotkey release, compact playback and thirty-minute warm Whisper residency.
- Codex Fast mode with model-specific speed and reasoning controls across desktop and Mini App.
- Clean extraction and restart updates with retained agent data and shared model storage.
- Native Windows handover and truthful successful-response status improvements.
- Forge command admission, owned-job Stop and Pause/finish custody repairs.

Read the [2.5.0 changes and evidence boundaries](desk/docs/RELEASE-2.5.0.md).

## Included in 2.4.0

- Independent Fish speech for local agents, alongside XTTS, with private keys,
  explicit voice/model selection and durable paid-preview recovery.
- Persistent optional voice components and model files, shared across program
  versions; personal samples stay with the agent and survive migration.
- Fullscreen Telegram Mini App access through your own bot, with the current
  tunnel address refreshed automatically. The temporary-address PWA flow is retired.
- Restored desktop-to-VPS transfer with SSH host verification, resumable import,
  persistent Stop and guarded recovery.
- Two explicit source-update cards, verified private configuration writes and
  aligned light/dark forms at desktop and phone widths.

Read the [2.4.0 changes and limits](desk/docs/RELEASE-2.4.0.md).

## The 2.3 desktop foundation

The stable release collects the 2.3 candidate work across the desktop, the agent
runtime and the update system:

- Praxis-style pages and a detailed right panel for actual model inputs, tool
  arguments, execution receipts, worker activity and results.
- Forge tasks with nested workers, observed model identity, partial outputs,
  history and explicit control/acceptance states.
- Durable host-owned updates that continue after a window closes, with source
  preservation, independent review, explicit clean replacement and rollback.
- Shared-application/multiple-core composition, scoped verification and isolated
  execution, with truthful cancellation and process custody.
- First-launch/migration flows that preserve existing profiles; a new agent can
  start with the Hélène constitution or custom text/file before provider login.
- Local Whisper/XTTS and remote Fish controls with free-form delivery, explicit
  voice/model selection and exact paid-preview recovery after an interrupted
  request or page reload. Remote provider credentials stay on the server.
- Portable Windows, Apple-silicon, Debian 12 and Fedora 44 archives, with inspected
  native Cocoa and Qt/X11 windows and explicit package/source evidence.

Read the [complete 2.3.0 feature and validation notes](desk/docs/RELEASE-2.3.0.md),
or [download 2.3.0](https://github.com/josephsteuerjr/praxis/releases/tag/v2.3.0).

## Your agent, your files

Memory is kept in inspectable Markdown and JSONL, with SQLite search indexes.
Conversations, projects, skills and retained runs stay with the agent's data
folder. Pause, Continue and emergency Stop give you direct control over its
work. Private memory and credentials are separate from the public source code.

Agents can search and edit files, use a shell and work with configured computer
tools. Forge coordinates engineering tasks, worker results and independent
review. The interface exposes the model's request, the observed execution and
the result returned to the model.

## Install, connect, update

Normal **Update** starts a durable, in-place job owned by the Python host,
not the setup window. Closing an observing window does not cancel that job;
Pause, Continue and Stop remain explicit controls. Reopening the interface
attaches to the same operation. The selected data folders stay connected.

The short setup/migration entry is separate: create a new agent, connect an
existing data folder, or migrate an old installation. It hands the work to the
host; the mechanical switch confirms the new program's startup or rolls back.
See [Update and migration ownership](desk/docs/UPDATE-SESSION-HOST-230.md).

Updates offer preserved source with conflict resolution, checks and independent
review, or clean release code. Memory, conversations, settings and keys stay
with the selected data folders. Legacy migration follows its explicit preview;
program code and agent data have separate ownership. New preserve updates bind
all selected core variants and one shared application into one candidate. One
coordinator/hand reconciles it, then one separate test launcher produces the
whole-composition report for independent review. Every affected profile's Stop
and Pause remain binding. Changed candidates need fresh matching evidence;
programme application/rollback does not move or mandatorily archive agent data.
Earlier admitted per-core operations retain their original protocol and receipts.

The incoming package owns the coordinator and verification policy, before the
installed program is replaced. Experimental preserve protocol v2 does not emulate
older RC verification bundles: an incompatible bundle refuses before application,
never silently changes Preserve into Clean. Clean replacement remains an explicit
choice that replaces authored program changes, not the separate agent data.

Verification binds the whole final composition and all upstream, integration and
cutover deltas. The normal tier runs a published contract floor, changed suites,
direct importing consumers and author-requested widening; unknown impact, verifier,
cutover, dependency and non-Python changes use the full recipe. Selected PASS is
not full PASS. Omitted lanes and core modules are listed in the review evidence.
`update.source` finish/verify accepts `full_tests`, `extra_tests`, `test_reason` to
widen; the executor CLI also offers `--full-tests`, `--extra-test`, `--test-reason`.

Windows uses one attempt-local ACL-protected Python/dependency copy, with private
source, home, build and cache directories per execution slot. Native children
cannot ordinarily write, create, replace or delete shared inputs; this is not a
hostile same-account-code sandbox. Other platforms retain private copies and
per-command dependency checks. Expensive preparation is limited separately from
execution. Flat core modules are partitioned before imports; nested discovery
retains its complete traversal. No mutable hardlinks or earlier test verdicts are
shared. Settled completion, Stop and report-publication failures clean disposable
stands; logs/receipts remain outside Temp. Unknown process custody retains its
stand. Hard crashes can leave a recorded stand for explicit reconciliation, not
an automatic age-based delete.

During an update the window can close for several minutes. Hélène opens it
again automatically; do not launch another copy while the update is running.

Desktop archives run as your logged-in user: no `su` or root desktop session
is needed.

**Restore upstream code**, beside Update, is the emergency route back to the
installed release's clean source while keeping current data. The reusable
`app/helene_setup.py` entry opens setup and also supports recovery.

## Models, Telegram and voice

Bring your own model access and credentials. Provider quotas and charges remain
with the provider. The standalone [Praxis relay](https://github.com/josephsteuerjr/praxis-relay)
is distributed separately.

Telegram supports a bot connection or a separate MTProto account. Their
capabilities follow the account's actual rights. The Mini App opens through the
bot at the host's current tunnel address; the host must remain online, or the
agent can be transferred to a supported VPS.

Whisper and XTTS can run locally when their optional components are installed.
Fish is an alternative synthesis provider using your own Fish API access.
CPU speech synthesis can take time. XTTS weights use the Coqui Public Model
License, including its non-commercial conditions. Consult the bundled licenses
and third-party notices.

## Source and contribution

This repository contains the Hélène desktop and the Praxis agent runtime.
Changes should describe the behavior they improve, the path actually exercised
and any remaining limits. Source tests, packaged installation and acceptance
on a person's machine are separate pieces of evidence.

Created by Yegor Kosyrev. Original and third-party attribution is retained in
[LICENSE](LICENSE) and [NOTICE](NOTICE).

Thanks to [Ouroboros](https://github.com/razzant/ouroboros) by
[Anton Razzhigaev](https://t.me/abstractDL) & Andrew Kaznacheev for the
open-source ideas that informed Praxis's exact-argv `run_command` with declared
outputs and scratch paths, and the design of its code navigation.
