"""The launcher chooses the program. Only the OS user chooses its state home.

A receipt in the profile must never select an interpreter or an installation.
Old packages, development directories and servers retain their own layout.
"""
from __future__ import annotations

import json
import os

if __package__:
    from .windows_paths import Path
else:
    from windows_paths import Path

FORMAT = 'helene-desktop-profile.v1'


def home():
    if os.name == 'nt':
        from localharness.first_start import Places
        return Places.current().profile / 'Helene'
    return Path.home() / 'Helene'


def portable(program):
    try:
        raw = (Path(program) / 'python-app.json').read_bytes()
    except FileNotFoundError:
        return False
    metadata = json.loads(raw.decode('utf-8-sig'))
    if not isinstance(metadata, dict):
        raise ValueError('Invalid Hélène package metadata')
    if metadata.get('server') or metadata.get('delivery') != 'portable':
        return False
    profile = metadata.get('desktop_profile')
    if profile is not None and profile != FORMAT:
        raise ValueError('Unsupported desktop profile format')
    return profile == FORMAT


def state(program):
    """Base of the roster, preferences and other mutable desktop documents."""
    return home() / 'desktop' if portable(program) else Path(program)


def program_for(root):
    """Resolve a roster root derived from a config, never from config contents."""
    root = Path(root)
    if root.name == 'desktop':
        program = Path(__file__).resolve().parents[2]
        if portable(program) and root.resolve() == state(program).resolve():
            return program
    return root


def prepare(program, *, stopped=None):
    """Run before the first-start wizard or host, never in the Stop path."""
    from .config_transaction import transaction
    from . import desktop_status
    from .first_start import plain
    from .legacy_desktop import migrate
    from .portable_profile import bind_program

    program = plain(program)
    profile = plain(home())
    legacy = profile.parent / '.praxis-desktop'
    if any(program.is_relative_to(path) or path.is_relative_to(program)
           for path in (profile, legacy)):
        raise ValueError('Extract Hélène outside both the profile and the former installation')
    if any(os.path.lexists(program / name) for name in ('helene.json', 'agents', 'kit-birth.json')):
        raise ValueError('This extraction contains local settings. Keep it and extract a clean copy separately.')
    with transaction(profile / 'desktop-first-open', timeout_sec=240):
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = plain(profile / 'desktop')
        if (profile / 'memory').is_dir() or (profile / '.git').exists():
            from .boot import protect_profile_git
            protect_profile_git(profile, program)
        migrate(program, profile, stopped=stopped)
        if not folder.exists():
            from .desktop_prior import adopt
            adopt(program, profile, stopped=stopped)
        folder.mkdir(mode=0o700, exist_ok=True)
        config = plain(folder / 'helene.json')
        has_settings = config.is_file()
        desktop_status.checked(program, has_settings)
        if has_settings:
            bind_program(program)
        elif (folder / 'portable-program.json').exists():
            raise ValueError('Existing profile configuration is missing; restore it before launching')
    return folder
