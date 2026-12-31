# Hélène for Linux

Extract the complete archive to a new folder, then run `./helene` there.
Python is included. Keep the executable permissions when extracting.
Use a desktop Linux installation with its normal graphics driver and base
C++ runtime (`libstdc++6`/`libgcc-s1` on Debian). The archive keeps that driver
paired with the operating system's libraries.

From 3.10, a clean ZIP makes a full working copy in
`~/.praxis-desktop/linux-x86_64-debian` or `~/.praxis-desktop/linux-x86_64-fedora`.
Keep this directory: `active.json` selects the working folder with your settings,
drafts, roster and edits. After startup you may discard the new extraction.
Another fresh ZIP opens the same installation. Use Update to change versions.
Do not delete older configured folders. To keep authored changes across the
first handoff, use Update in the old program before opening a fresh ZIP.
After the switch, do not launch the old copy, including from pinned shortcuts.

Without an existing agent the first window lets you create one or connect an
existing data folder. Back up both the working copy and your profiles. The
default data folder is `~/Helene`, separate from the application.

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
