# Hélène for Apple silicon

Unpack the complete archive into a new folder and open
**Helene.app** inside it. Python, the interface and the agent code are included.
Keep Helene.app in its folder. The `Portable-` ZIP includes the version in the
folder name; the updater ZIP uses `Helene` without a version. No system service,
administrator installation, Tauri shell or global Python installation is used.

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

Without an existing agent, create one or connect an existing data folder. The new
profile defaults to **~/Helene**, outside the program folder. For a new agent,
choose the Hélène constitution or your own editable text or file. API connections do
not need a relay. Choosing a ChatGPT subscription uses the bundled native
Praxis Relay and opens its sign-in settings. The agent remains
paused until you sign in and explicitly continue it.

The folders **app/** and **tree/** contain editable Python. The profile keeps
conversations, queued work, device bindings and phone pairing records. A fixed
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
