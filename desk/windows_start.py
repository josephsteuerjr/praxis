"""The clickable Windows binary's single Python first-start entry."""
import argparse
import os
from pathlib import Path
import runpy
import sys


def ordinary(root,arguments):
    entry=root/'app/python_app.py'
    sys.argv=[str(entry),'--root',str(root),*arguments]
    runpy.run_path(str(entry),run_name='__main__')


def main(argv=None,*,places=None):
    values=list(sys.argv[1:] if argv is None else argv)
    parser=argparse.ArgumentParser(add_help=False);parser.add_argument('--root',type=Path,required=True)
    known,arguments=parser.parse_known_args(values);root=known.root.resolve()
    # Emergency Stop and admitted session observers retain their own entry.
    if any(flag in arguments for flag in ('--panic','--session-job')):
        return ordinary(root,arguments)
    from localharness import portable_seed
    result=portable_seed.bootstrap(root,arguments,interactive=__name__=='__main__')
    if result is not None:return result
    from localharness.desktop_layout import portable
    private=portable(root) or portable_seed.managed(root)
    if private:
        from localharness.first_start import Places
        os.environ['HELENE_USER_DATA']=str((places or Places.current()).data)
    from localharness import clean_update,clean_startup
    if clean_update.ready(root) or ('--migration' not in arguments and clean_startup.pending(root) is not None):
        from localharness.package_notice import read
        from localharness.program_state import operation_root
        note=read(operation_root(root,create=False)/'python-migration.json')
        if not private:os.environ['HELENE_USER_DATA']=note['data_paths'][0]
        if not note.get('startup_proof') and '--migration' not in arguments:
            arguments=[*arguments,'--migration',note['id']]
        return ordinary(root,arguments)
    from localharness import first_start
    from localharness.first_start_profile import prepared
    selected=first_start.places_for(root,places)
    completed=prepared(root,selected)
    if completed and not private:os.environ['HELENE_USER_DATA']=str(selected.data)
    # Existing authenticated update/startup consumers retain their own custody.
    # Emergency Stop must never trigger installation work.
    if any(flag in arguments for flag in ('--panic','--migration','--session-job')):
        return ordinary(root,arguments)
    if completed:
        changed=first_start.handover(root,places=selected)
        first_start.ensure_config(root,places=selected,refresh_profile=changed)
        if first_start.configured(root,selected):
            return ordinary(root,arguments)
    from first_start_window import main as window
    return window(root,places=selected)


if __name__=='__main__':
    try:raise SystemExit(main())
    except Exception as error:
        if presenter := sys.modules.get('localharness.desktop_status'):
            presenter.close()
        from localharness.bootstrap_ready import signal
        signal(failed=True)
        if os.name=='nt' and '--prepare-only' not in sys.argv:
            import ctypes
            from localharness.ui_language import error_text
            ctypes.windll.user32.MessageBoxW(None,error_text(error,Path(__file__).resolve().parents[1]),'Hélène',0x10)
        raise SystemExit(1)
