# Hélène for Intel Mac

Unpack the complete archive into a new folder and open **Helene.app**
inside it. Keep the app, runtime and other files together in the Helene folder.
Python and the interface are included. No system Python or administrator
installation is needed. This package targets **macOS 14 or later, Intel x86_64**.

From 3.10, a clean ZIP makes a full working copy in
`~/.praxis-desktop/macos-x86_64`. Keep this directory: `active.json` selects the
working folder with your settings, drafts, roster and edits. After startup you
may discard the new extraction. Another fresh ZIP opens the same installation.
Use Update to change versions. Do not discard older configured folders. To keep
authored changes across the first handoff, use Update in the old program first.
After the switch, do not launch the old copy, including from the Dock.
Back up both the working copy and your profiles.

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
