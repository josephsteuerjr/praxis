# Hélène for Linux

Extract the complete archive to a new folder, then run `./helene` there.
The `Portable-` ZIP includes the version in the folder name; the updater ZIP
uses `Helene` without a version.
Python is included. Keep the executable permissions when extracting.
Use a desktop Linux installation with its normal graphics driver and base
C++ runtime (`libstdc++6`/`libgcc-s1` on Debian). The archive keeps that driver
paired with the operating system's libraries.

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

Without an existing agent the first window lets you create one or connect an
existing data folder.

ChatGPT subscriptions use the bundled native Praxis Relay. Sign in from
Settings, then choose Continue. API keys
can be entered directly during agent creation.

No system service is required.

The desktop automation component requires an X11 session. A Wayland desktop
may restrict screen capture, input and accessibility; those capabilities are
not claimed until separately verified on that desktop.

The application code is editable Python under `app/` and `tree/`. Ancient
versions migrate to clean upstream code. Preserving edits and resolving
conflicts requires a supported modern baseline and the update workflow.

Runtime and native dependency notices accompany the archive. Optional voice
components are offered only when a matching Linux payload has been qualified.

## Агент может менять себя

Конфигурация модели (`data/memory/llm.json`) принадлежит агенту: потолки токенов,
усилие, фолбэки — он правит её сам, изменения вступают в силу на следующем ходу.
Исходники ядра и канала окна едут в поставке читаемым текстом, так что агент
может чинить себя малыми правками на месте (с бэкапом) и подсказывать, что
должно уехать в следующий выпуск. Фронты — собранный TypeScript: их меняют в
исходниках и пересобирают, обновления приносят готовое.
