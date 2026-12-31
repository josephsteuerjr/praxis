"""Pin the server relay at Docker build time, outside the mutable mounts."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys


def prepare(inputs, dest, relay):
    target = relay.runtime_target()
    native = json.loads((inputs / 'helene-build.json').read_bytes()).get('server_target')
    product = inputs / 'server' / ('relay-' + target)
    name = 'praxis-relay-headless'
    if not native and target == 'linux-arm64':
        # An application-created ARM kit without subscription needs no relay.
        # The transfer helper refuses subscription here before publication.
        return
    if native and not product.exists():
        # Older native kits only had this directory. It still must match
        # the release pin and complete native passport below.
        product = inputs / 'relay-product'
    # Never select the desktop executable or the previous relay mount. The
    # standalone upstream release lacks this edition's served-model contract.
    passport = json.loads((product / 'BUILD-PASSPORT.json').read_bytes())
    if ((native or 'linux-x86_64') != target or passport.get('target') != target
            or passport.get('format') != 'helene-server-relay.v1'
            or passport.get('version') != relay.PIN['version']
            or passport.get('sha256') != hashlib.sha256((product / name).read_bytes()).hexdigest()):
        raise ValueError('Server relay does not match the edition and architecture')
    home = dest / 'relay-product'
    home.mkdir(parents=True)
    for item in (name, 'BUILD-PASSPORT.json', 'LICENSE', 'LICENSE-APACHE', 'NOTICE'):
        shutil.copyfile(product / item, home / item)
    (home / name).chmod(0o755)
    exe = dest / 'relay-product' / name
    result = subprocess.check_output([str(exe), '--version'], text=True, timeout=30)
    if result.split()[:3] != ['Praxis', 'Relay', relay.PIN['version']]:
        raise ValueError('Unexpected server relay version')


if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
    from localharness import standalone_relay
    prepare(Path(sys.argv[1]), Path(sys.argv[2]), standalone_relay)
