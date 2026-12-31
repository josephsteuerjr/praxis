# Hélène for Apple silicon

Unpack the complete archive into a new folder and open
**Helene.app** inside it. Python, the interface and the agent code are included.
Do not move Helene.app out of the surrounding Helene folder. No system service,
administrator installation, Tauri shell or global Python installation is used.

From 3.10, a clean ZIP makes a full working copy in
`~/.praxis-desktop/macos-arm64`. Keep this directory: `active.json` selects the
working folder with your settings, drafts, roster and edits. After startup you
may discard the new extraction. Another fresh ZIP opens the same installation.
Use Update to change versions. Do not discard older configured folders. To keep
authored changes across the first handoff, use Update in the old program first.
After the switch, do not launch the old copy, including from the Dock.

Without an existing agent, create one or connect an existing data folder. The new
profile defaults to **~/Helene**, outside the program folder. For a new agent,
choose the Hélène constitution or your own editable text or file. API connections do
not need a relay. Choosing a ChatGPT subscription uses the bundled native
Praxis Relay and opens its sign-in settings. The agent remains
paused until you sign in and explicitly continue it.

The working **app/** and **tree/** folders contain editable Python. Back up
both the working copy and your profiles; the separate profile keeps its
conversations, queued work, device bindings and phone pairing ledger. A fixed
phone origin also needs its existing external HTTPS route to remain available;
temporary automatic tunnel addresses can change.

Use the application's update controls to preserve authored changes or choose
clean code with the current profile. An interrupted update has a recovery path;
retain its receipts until startup is confirmed. Connecting another data folder
does not delete the previous one. During an update, the window can close for
several minutes and reopen automatically. Do not launch a second copy while
the update is running.

Source-preserving updates and native patch operations require Git on PATH.
The base archive does not bundle Git. Check `git --version` before using those
features; Apple's Command Line Tools provide it. Full source checks can refuse
an installation when their declared tools or tests are unavailable or fail.

The release packet supplies the pinned **Whisper** library ZIP separately for
offline installation. To
prepare it offline, with the application closed, run from the working folder:

```
./runtime/bin/python3 -B app/localharness/component_downloads.py --prepare . --extensions whisper --offline /path/to/component-archives
```

Recognition models are selected separately in the voice card. **XTTS** is marked
unavailable until a qualified Mac runtime/model pack is supplied; existing voice
installations are retained. Component terms and the base native
dependency attribution texts are under **licenses/**; Python dependency licenses
remain beside their packages in **runtime/**. The application bundle is signed
ad hoc for this distribution, without Apple notarization. Native CI evidence does
not replace acceptance of microphone, screen recording and Accessibility
permissions on the owner's Mac.

## Агент может менять себя

Конфигурация модели (`data/memory/llm.json`) принадлежит агенту: потолки токенов,
усилие, фолбэки — он правит её сам, изменения вступают в силу на следующем ходу.
Исходники ядра и канала окна едут в поставке читаемым текстом, так что агент
может чинить себя малыми правками на месте (с бэкапом) и подсказывать, что
должно уехать в следующий выпуск. Фронты — собранный TypeScript: их меняют в
исходниках и пересобирают, обновления приносят готовое.
