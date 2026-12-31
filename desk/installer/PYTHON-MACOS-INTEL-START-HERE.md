# Hélène for Intel Mac

Unpack the complete archive into a new folder and open **Helene.app**
inside it. Keep the app, runtime and other files together. The `Portable-` ZIP
includes the version in the folder name; the updater ZIP uses `Helene` without a version.
Python and the interface are included. No system Python or administrator
installation is needed. This package targets **macOS 14 or later, Intel x86_64**.

The launcher shows the startup steps, including the check for older installations.
Connecting an existing local agent's memory is separate from upgrading it.
If an upgrade is needed, follow its progress in the main window.

The desktop ZIP runs directly from the folder you open. Keep it outside
`~/Helene`: that is your profile, including settings in `~/Helene/desktop`.
To switch builds, quit Hélène completely, extract a compatible ZIP into a new
folder and start it there. No hidden installation chooses the version. Replacing
code does not roll back profile changes or carry over your source edits.
Back up the stopped profile and save any edits before discarding old code.

If the 3.10 updater puts 4.0 inside the old hidden installation, Hélène
shows its progress before starting the agent, creates a program folder in
Downloads and restarts from there. Use that folder for later launches, not
an old shortcut. If you extract 4.0 yourself, Hélène
runs where you opened it. On first launch Hélène checks for
`~/.praxis-desktop` and removes the old installation only after verifying that
its data is safe. If the check fails, keep the old folder for recovery. Never
unpack a ZIP over an older installation or your profile.

Without an existing agent, create one or connect an existing data folder.
The default profile is **~/Helene**, separate from the program. Choosing a
ChatGPT subscription uses the bundled Intel build of Praxis Relay;
direct API connections do not need it. Sign in and explicitly continue the agent.

Use the application's update controls for clean updates or preserving authored
changes. Keep recovery receipts if an update is interrupted. Source-preserving
updates require Git on PATH; Apple's Command Line Tools provide it.

Local **Whisper and XTTS are unavailable in this Intel package**. In particular,
ONNX Runtime does not publish a macOS Intel wheel for the included Python 3.14.
Remote speech and the Fish API do not require those local engines. Previously
installed model data is retained; retaining data is not engine compatibility.

The app uses an ad hoc signature, without Apple notarization. If macOS blocks
the first launch, use its Privacy & Security settings to allow this app.
Microphone, Screen Recording and Accessibility permissions must be granted
on the user's Mac when those features are needed. Native CI does not verify
physical microphone input or the user's permission choices.

Dependency licenses are in **licenses/** and beside Python packages in
**runtime/**. The package's qualification receipt records the macOS version
actually used for native testing; a declared minimum is not an execution test
on every older macOS release.

## Агент может менять себя

Конфигурация модели (`data/memory/llm.json`) принадлежит агенту: потолки токенов,
усилие, фолбэки — он правит её сам, изменения вступают в силу на следующем ходу.
Исходники ядра и канала окна едут в поставке читаемым текстом, так что агент
может чинить себя малыми правками на месте (с бэкапом) и подсказывать, что
должно уехать в следующий выпуск. Фронты — собранный TypeScript: их меняют в
исходниках и пересобирают, обновления приносят готовое.
