"""Restore a candidate, build on this runner and exercise the packaged Python."""
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import zipfile


def main():
    target, destination = sys.argv[1], Path(sys.argv[2]).resolve()
    destination.mkdir(parents=True, exist_ok=True)
    src = Path(__file__).resolve().parent
    candidate = json.loads((src/"candidate.json").read_bytes())
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        archive = work / "source.zip"
        with archive.open("xb") as out:
            for part in sorted((src/"source-parts").iterdir()):
                with part.open("rb") as stream:
                    shutil.copyfileobj(stream,out)
        with archive.open("rb") as stream:
            if hashlib.file_digest(stream,"sha256").hexdigest() != candidate["sha256"]:
                raise ValueError("Input source archive hash mismatch")
        with zipfile.ZipFile(archive) as z:
            z.extractall(work/"input")
        original, = (work/"input").iterdir()
        if target == 'relay-vps':
            if sys.platform != 'linux' or platform.machine() != 'x86_64':
                raise RuntimeError('A native Linux x64 builder is required')
            sys.path.insert(0, str(original/'release'))
            from embedded import compile_relay
            native = compile_relay(original, work, 'linux-x86_64', False)
            for name in ('praxis-relay-headless', 'BUILD-PASSPORT.json', 'LICENSE', 'LICENSE-APACHE', 'NOTICE'):
                shutil.copyfile(native/name, destination/name)
            return
        if not target.startswith('server-'):
            os.environ['HELENE_VPS_RELAY'] = str(src/'vps-relay')
        run = lambda *cmd: subprocess.run(list(map(str,cmd)),check=True)
        run(sys.executable,original/"release/kit.py","restore","--commit",candidate["commit"],"--to",work/"source")
        run(sys.executable,work/"source/release/kit.py","build","--target",target,"--cache",work/"cache","--out",destination)
        record = json.loads((destination/(target+".json")).read_bytes())
        if record["source_commit"] != candidate["commit"]:
            raise ValueError("Build came from another source")
        with next(destination.glob("Helene-*-source.zip")).open("rb") as stream:
            if hashlib.file_digest(stream,"sha256").hexdigest() != candidate["sha256"]:
                raise ValueError("Rebuilt source archive bytes differ across hosts")
        with zipfile.ZipFile(destination/record["asset"]) as z:
            meta = json.loads(z.read("Helene/RELEASE-ORIGIN.json"))
            passport = json.loads(z.read('Helene/relay-product/BUILD-PASSPORT.json'))
            assert passport['edition'] == 'helene-' + meta['version']
            assert passport['source_commit'] == meta['source_commit'] == candidate['commit']
            if target == 'server-linux-arm64':
                for name in ('praxis-relay-headless', 'BUILD-PASSPORT.json', 'LICENSE', 'LICENSE-APACHE', 'NOTICE'):
                    assert z.read('Helene/server/relay-linux-arm64/'+name) == z.read('Helene/relay-product/'+name)
            guide = z.read("Helene/START-HERE.md").decode()
            assert meta["map"] in guide and meta["source_archive"] in guide
            assert hashlib.sha256(z.read("Helene/"+meta["map"])).hexdigest()==meta["map_sha256"]
            if not target.startswith("server-"):
                prefix = 'Helene/server/relay-linux-x86_64/'
                vps = json.loads(z.read(prefix+'BUILD-PASSPORT.json'))
                assert vps['source_commit'] == candidate['commit'] and vps['target'] == 'linux-x86_64'
                assert hashlib.sha256(z.read(prefix+'praxis-relay-headless')).hexdigest() == vps['sha256']
                runtime = ("runtime/python.exe" if os.name=="nt" else "runtime/bin/python3")
                for member in z.infolist():
                    name=member.filename.removeprefix("Helene/")
                    if name==runtime or name.startswith("runtime/") and not name.startswith("runtime/bin/"):
                        file=Path(z.extract(member,work/"smoke"))
                        if not file.is_dir() and member.external_attr>>16&0o111:
                            file.chmod(0o755)
                probe=Path(z.extract("Helene/tree/room_identity.py",work/"smoke"))
                if target == 'windows-x86_64':
                    runtime_dir = work/'smoke/Helene/runtime'
                    git = runtime_dir/'git/cmd/git.exe'
                    env = {k:v for k,v in os.environ.items() if k.upper() in ('WINDIR','SYSTEMROOT','COMSPEC','PATHEXT','TEMP','TMP')}
                    win = Path(env['SYSTEMROOT'])
                    env.update(PATH=os.pathsep.join(map(str,(runtime_dir,git.parent,win/'System32',win))),
                               HOME=str(work),GIT_CONFIG_NOSYSTEM='1',GIT_ALLOW_PROTOCOL='file')
                    for args in [('init','--bare','sample.git'),('clone','--local','--no-hardlinks','sample.git','copy')]:
                        subprocess.run([git,*args],cwd=work,env=env,check=True)
                browser = b"playwright==" in z.read("Helene/app/requirements-desk.txt")
                acceptance = (
                    "import av, io, wave; assert av.__version__ == '18.0.0'; "
                    "wav=io.BytesIO(); w=wave.open(wav,'wb'); w.setparams((1,2,16000,0,'NONE','')); "
                    "w.writeframes(bytes(32000)); w.close(); wav.seek(0); "
                    "c=av.open(wav, metadata_errors='ignore'); assert next(c.decode(audio=0)).samples>0; c.close(); "
                ) + ("import playwright, greenlet; " if browser else "")
                run(work/"smoke/Helene"/runtime,"-I","-c",
                    acceptance + "import runpy,sys; m=runpy.run_path(sys.argv[1]); assert m['root_chat_id']({}) is None; print(sys.version)",probe)
        (destination/(target+"-native.json")).write_text(json.dumps({"commit":candidate["commit"],
            "target":target,"host":platform.platform(),"packaged_python":not target.startswith("server-")},indent=2))


if __name__=="__main__":
    main()
