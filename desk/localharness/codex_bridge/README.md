# Codex Voice in Hélène

**Dictation only?** No extra Python, CLI or media service is needed. Choose the
ChatGPT subscription as the primary model connection, sign in through Hélène's
Relay, enable Codex Voice, then select Codex for recognition and enable hearing.
Use a supported primary model (`gpt-6.2-sol`, `gpt-6.2-astra` or `gpt-6.3-astra`).
The recording goes to the active Relay subscription. Turning on Codex Voice does
not itself replace the existing recognition or synthesis provider.

**For the voice list, preview and speech**, the host also needs a private media
Python and a separate, signed-in official Codex CLI. Hélène starts and stops the
bridge itself. It reads the account's current voice. It never writes the
account preference; change that in ChatGPT if needed, then refresh the list and
save the matching voice in Hélène. Changing the account preference there affects
other clients of the same ChatGPT account. No microphone or speaker is opened by
the bridge. A local readiness check is not proof of account access to Realtime.

## Data, network and quotas

- The CLI sends the text to Codex Realtime. Before releasing audio, the bridge
  verifies the transcript and sends the generated sound once to Relay for an
  independent transcription. Both accounts can incur usage. They can differ:
  switching a Relay slot does **not** switch the CLI profile. All opted-in agents
  launched in the same Hélène environment use the configured synthesis profile.
  Use separate environments if different operators need different accounts.
- The CLI and WebRTC do **not** inherit Relay's proxy. They need a direct route,
  including outbound UDP. The provider may see local ICE address candidates.
  Don't enable this mode if your network policy disallows that. No public
  STUN/TURN server is configured. The bridge and Relay must share a private
  loopback namespace; do not expose either port. The bridge normally listens
  16 above Relay's port (5011 → 5027; wrapping within 1024–65535). Leave both
  free. In multi-agent setups, avoid overlap with other profiles and channels.
- Missing audio, changed selection, unsupported models, unexpected tools and
  transcript discrepancies block speech. Pronunciation of names and digits can
  trigger a mismatch. A failed phrase is not automatically repeated. Stopping
  local playback does not prove upstream processing or billing stopped.

## Desktop setup

Use a trusted machine and OS account. Download the **native** official Codex CLI
0.180.0 separately for the host architecture. Use the actual `codex` or
`codex.exe`, not a shell/npm wrapper, `.cmd` or `.bat`. The experimental RPCs
can change; recheck behavior if you change the CLI version. Use a new private
profile outside projects, agent data and program folders, without instructions,
hooks, custom providers, tools, plugins or endpoint overrides. Do not copy any
login files from Relay or from another user. Keep this CLI login private.

From the extracted package root, with an independent CPython 3.12 installation,
replace the example CLI path and run the following in a terminal. In a source
checkout replace `app/` with `desk/` in the requirements path. No packages need
to be installed into Hélène's own interpreter.

```sh
export PRAXIS_VOICE_CODEX=/absolute/path/to/native/codex
export HELENE_VOICE_CODEX_HOME="$HOME/.helene-voice-codex"
export HELENE_VOICE_PYTHON="$HOME/.helene-voice-media/bin/python"
mkdir -m 700 "$HELENE_VOICE_CODEX_HOME"
python3.12 -m venv "$HOME/.helene-voice-media"
"$HELENE_VOICE_PYTHON" -m pip install --only-binary=:all: -r app/localharness/codex_bridge/requirements.txt
CODEX_HOME="$HELENE_VOICE_CODEX_HOME" "$PRAXIS_VOICE_CODEX" login
```

Windows PowerShell (use your `python` command if `py -3.12` isn't installed):

```powershell
$env:PRAXIS_VOICE_CODEX = 'C:\absolute\path\to\native\codex.exe'
$env:HELENE_VOICE_CODEX_HOME = "$HOME\.helene-voice-codex"
$env:HELENE_VOICE_PYTHON = "$HOME\.helene-voice-media\Scripts\python.exe"
New-Item -ItemType Directory -Path $env:HELENE_VOICE_CODEX_HOME
py -3.12 -m venv "$HOME\.helene-voice-media"
& $env:HELENE_VOICE_PYTHON -m pip install --only-binary=:all: -r app/localharness/codex_bridge/requirements.txt
$previous = $env:CODEX_HOME
try { $env:CODEX_HOME = $env:HELENE_VOICE_CODEX_HOME; & $env:PRAXIS_VOICE_CODEX login }
finally { $env:CODEX_HOME = $previous }
```

Use ChatGPT login, not an API key. Fully quit Hélène, then start it from the
same environment (`.\helene.exe`, `./helene`, or `./Helene.app/Contents/MacOS/Helene`).
For subsequent launches supply the same three absolute paths to the launching
process. Never put secrets in command arguments or a desktop shortcut. The host
generates a separate internal token; do not set `PRAXIS_VOICE_KEY` yourself.
If the required wheels are unavailable on a platform, leave the speech bridge
off there. The subscription and dictation are independent of this venv.

## Linux server (optional, administrator setup)

The host does not copy a desktop CLI, its login or the media venv to a VPS.
Re-provision them on the target if speech is wanted. Use the matching server
image and CPU architecture, not a desktop venv. Keep the two distinct service
users enabled; the bridge is not started as root. The following example assumes
one Hélène container, named `helene`, already deployed; keep your actual compose
project, container name, host ports and any existing override files unchanged.
Do not start a retired deployment or clear a Stop for this setup.

1. Prepare private host directories outside the installation and Docker build
   context: `/srv/helene-voice/media`, `/srv/helene-voice/login` and
   `/srv/helene-voice/native`. Put the matching official native Linux executable
   at `native/codex`. The binary and venv must be readable/executable by `desk`;
   the empty `login` directory must be private and writable by `desk` (UID 10002
   in the supplied image; account for any UID mapping).
2. Create the venv **in the target image**, mounted at its final location. From
   the installation directory, e.g.:

   ```sh
   image=$(docker inspect -f '{{.Image}}' helene)
   docker run --rm --entrypoint sh -v /srv/helene-voice/media:/voice/media \
     "$image" -ec 'python -m venv /voice/media && /voice/media/bin/python -m pip install --only-binary=:all: -r /opt/helene/app/localharness/codex_bridge/requirements.txt'
   docker run --rm -it --user desk -e HOME=/home/desk -e CODEX_HOME=/voice/login \
     -v /srv/helene-voice/native:/voice/native:ro -v /srv/helene-voice/login:/voice/login \
     --entrypoint /voice/native/codex "$image" login --device-auth
   ```

3. Save a local override under `server/`, for example `server/voice.yml`:

   ```yaml
   services:
     helene:
       environment:
         HELENE_VOICE_PYTHON: /voice/media/bin/python
         HELENE_VOICE_CODEX_HOME: /voice/login
         PRAXIS_VOICE_CODEX: /voice/native/codex
       volumes:
         - /srv/helene-voice/media:/voice/media:ro
         - /srv/helene-voice/native:/voice/native:ro
         - /srv/helene-voice/login:/voice/login
   ```

4. Include `-f server/voice.yml` **after** the existing `-f server/docker-compose.yml`
   and any other overrides when recreating the same service. Keep the override
   under `server/` so the updater can read it. After changing Codex Voice activation
   or the Relay port restart the whole server harness, not only Relay. Recheck
   media wheels and CLI compatibility after image changes.

## Verification and provenance

After restart, use Hélène's voice list first. This checks access without playing
anything or changing the account. A missing bridge means check all three paths,
access permissions, media dependencies, the free loopback port and the host's
`codex-voice.log`. Log in to the dedicated CLI profile again if requested.
The bundled **Hélène edition** Relay supports model attribution on agent speech
calls. An independent binary selected via `relay.executable` must support the
same voice routes **and** terminal `relay_served_model` attribution for those
calls. Public Relay 1.6.0 alone supports dictation and the voice routes but
lacks that attribution. The Docker host uses its own pinned Linux edition in
place of a transferred desktop path.

Source: [Praxis Relay bridge](https://github.com/josephsteuerjr/praxis-relay/tree/d50169b610e0243ce8b61961038603fed6f4bdf0/bridge),
MIT (see `LICENSE`). Media, dictation and HTTP modules are from that revision;
`codex.child_environment` also accepts an explicit environment for supervision.
The account-write utility is intentionally absent. The Hélène entry point is
`../voice_bridge.py` (supervisor-only), not the standalone donor's HTTP entry.
