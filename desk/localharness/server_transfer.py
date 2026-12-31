"""GUI-owned SSH transfer. Credentials arrive over stdin and never enter agent context."""
from __future__ import annotations
import argparse
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import socket
import sys
import tarfile
import tempfile
import time
import urllib.parse
import urllib.request

# Embedded Windows Python ignores the script directory in sys.path.
sys.path[:0]=[str(Path(__file__).resolve().parent),str(Path(__file__).resolve().parents[1])]
import paramiko
import boot
import carry
import remote_locator
import owner_stop
from server_destination import destination, accepted
from deskd.connection_checks import check_telegram

class TransferError(RuntimeError):
    def __init__(self,message,*,code='transfer_error'):
        super().__init__(message)
        self.code=code
TARGET='/opt/helene'
TOKEN_PATH=TARGET+'/data/.serverboot/desk-token'
MARKER_PATH=TARGET+'/.window-transfer.json'

def receipt_path(config_path):
    config=carry._read_config(config_path)
    return carry.tree_of(config_path,config)/'memory/.state/server-transfer.json'

def saved_transfer(config_path):
    path=receipt_path(config_path)
    legacy=config_path.parent/('.server-transfer-'+hashlib.sha256(str(config_path.resolve()).encode()).hexdigest()[:20]+'.json')
    adjacent=config_path.with_name(config_path.name+'.server-transfer.json')
    if not path.exists() and adjacent.exists():path=adjacent
    if not path.exists() and legacy.exists():path=legacy
    try:
        row=json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(row,dict) or not re.fullmatch(r'[0-9a-f]{24}',str(row.get('id',''))):raise ValueError()
        return row
    except FileNotFoundError:return {}
    except (OSError,ValueError):raise TransferError('Квитанция переноса не прочиталась. Местный запуск заблокирован; сохрани архив и проверь сервер') from None

def save_transfer(config_path,row):
    _write_receipt(receipt_path(config_path),row)


def _write_receipt(path,row):
    from private_files import write_private
    write_private(path,(json.dumps(row,ensure_ascii=False)+'\n').encode())

@contextlib.contextmanager
def custody(config_path):
    # OS lock survives UI/helper races; the kernel releases it on helper death.
    path=receipt_path(config_path).with_suffix('.lock')
    path.parent.mkdir(parents=True,exist_ok=True)
    with path.open('a+b') as lock:
        lock.seek(0);lock.write(b'0');lock.flush();lock.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(lock.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:raise TransferError('Перенос уже выполняется в другом окне') from None
        try:yield
        finally:
            if os.name=='nt':
                lock.seek(0);msvcrt.locking(lock.fileno(),msvcrt.LK_UNLCK,1)
            else:fcntl.flock(lock,fcntl.LOCK_UN)

@contextlib.contextmanager
def phone_custody(config_path):
    from phone_tunnel.platform_support import acquire_file_lock,release_file_lock,PlatformSupportError
    folder=receipt_path(config_path).parent/'phone-access';folder.mkdir(parents=True,exist_ok=True)
    try:handle=acquire_file_lock(folder/'runtime.lock',timeout_sec=1)
    except PlatformSupportError:raise TransferError('Прежний телефонный канал ещё работает. Дождись Stop и повтори перенос') from None
    try:yield
    finally:release_file_lock(handle)

def same_destination(row,raw):
    return bool(row.get('id')) and row.get('destination')==list(parameters(raw)) and row.get('fingerprint')==raw.get('fingerprint') and row.get('deployment',destination({}))==destination(raw)

def _outbound(row):
    if row and (row.get('return') or row.get('phase') not in ('archive','installing','connecting','ready','server-stopped')):
        raise TransferError('Перенос закрыт для возврата. Заверши возврат и открой актуального агента.')
    return bool(row) and row['phase']!='server-stopped'


def _next_deployment(row):
    # Keep the retired server intact, including its durable installation fence.
    # A new departure can reuse the host and port, but not the Compose namespace.
    previous=destination(row)
    suffix='-'+row['id'][:8]
    project=previous['project'][:48-len(suffix)]+suffix
    directory=previous['directory']+suffix
    if len(directory)>180:
        directory='/'+directory.split('/')[1]+'/helene'+suffix
    return {'directory':directory,'project':project,'container':project,'port':previous['port']}


def status(config_path):
    row=saved_transfer(config_path)
    message=''
    if row.get('phase')=='server-stopped':
        message='Серверная копия остановлена. Для нового переноса нужна отдельная папка и проект.'
    elif row.get('return') or row.get('phase')=='returned-retired':
        message='Эта копия закрыта для отправки. Заверши возврат или открой вернувшегося агента.'
    elif row:
        message='Предыдущий перенос сохранён. Укажи тот же сервер и нажми «Продолжить перенос»; память повторно импортирована не будет.'
    return {'ok':True,'pending':bool(row),'phase':row.get('phase'),'host':(row.get('destination') or [''])[0],
            'archive':row.get('archive'),'message':message,
            **({'next_deployment':_next_deployment(row)} if row.get('phase')=='server-stopped' else {}),
            **({'deployment':row.get('deployment',destination({})),'ssh_port':row['destination'][1],'login':row['destination'][2]} if row else {})}

def transfer_scope(config_path):
    """Read-only review before the move: what travels, external projects, what stays."""
    from localharness.carry_scope import discover, home_exclusions
    found=discover(config_path)
    for item in found['roots']:
        item['links']=[{'path':link['path'],'target':link['target'],'error':link['error']} for link in item['links']]
        item['empty_directories']=len(item['empty_directories'])
    host=[{'path':path.rstrip('/'),'reason':'принадлежит этому компьютеру'} for path in carry.SKIP_PATHS]
    for item in found['roots']:
        if item['kind'] == 'data':
            host.extend({'path':name.rstrip('/'),'reason':'настройки программы и другие агенты'}
                        for name in home_exclusions(item['path']))
    host.append({'path':'*.log в корне данных','reason':'журналы процессов этого компьютера'})
    return {'ok':True,'scope':found,'host_exclusions':host}

def chosen_projects(config_path,decisions):
    """Owner decisions for external projects; only reviewed candidates may travel."""
    if not decisions:return []
    from localharness.carry_scope import discover
    known={os.path.normcase(str(Path(item['path']).resolve())):item['path'] for item in discover(config_path)['projects']}
    chosen=[]
    for row in decisions:
        if not isinstance(row,dict) or not isinstance(row.get('path'),str):raise TransferError('Решение о проекте не прочиталось. Открой перенос заново')
        key=os.path.normcase(str(Path(row['path']).resolve()))
        if key not in known:raise TransferError('Проект не из проверенного списка: '+row['path']+'. Открой перенос заново')
        if row.get('bring') is True:chosen.append(known[key])
    return chosen

def fingerprint(key):return 'SHA256:'+base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')
def parameters(raw):
    host=str(raw.get('host') or '').strip().strip('[]')
    login=str(raw.get('login') or 'root').strip()
    try:port=int(raw.get('port') or 22)
    except (ValueError,TypeError):raise TransferError('Порт SSH должен быть числом')
    if not host or len(host)>253 or not re.fullmatch(r'[A-Za-z0-9.:-]+',host) or host.startswith('-') or not 1<=port<=65535:
        raise TransferError('Укажи адрес сервера и порт SSH из его панели')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]*',login):raise TransferError('Проверь логин сервера')
    return host,port,login

class Pin(paramiko.MissingHostKeyPolicy):
    def __init__(self,expected):self.expected=expected
    def missing_host_key(self,client,hostname,key):
        if fingerprint(key)!=self.expected:raise TransferError('Ключ сервера изменился. Сначала проверь подключение заново',code='ssh_host_key_changed')

def connect(raw,*,on_client=None):
    from localharness.server_connections import authentication
    host,port,login=parameters(raw)
    expected=str(raw.get('fingerprint') or '')
    client=paramiko.SSHClient()
    if expected:client.set_missing_host_key_policy(Pin(expected))
    else:
        with contextlib.suppress(OSError):client.load_system_host_keys(str(Path.home()/'.ssh/known_hosts'))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:auth=authentication(raw)
    except ValueError as error:
        client.close();raise TransferError(str(error),code='ssh_credentials_invalid') from None
    try:
        if on_client:on_client(client)
        def transport_factory(sock,**options):
            class Pending:
                def close(self):
                    # SSHClient has not assigned _transport yet. Closing only
                    # that client here loses cancellation before the banner.
                    with contextlib.suppress(OSError):sock.shutdown(socket.SHUT_RDWR)
                    sock.close();client.close()
            pending=Pending()
            try:
                if on_client:on_client(pending)
                return paramiko.Transport(sock,**options)
            except BaseException:
                pending.close();raise
        client.connect(host,port=port,username=login,**auth,
                       timeout=15,auth_timeout=20,banner_timeout=15,allow_agent=False,look_for_keys=False,
                       **({'transport_factory':transport_factory} if on_client else {}))
        if on_client:on_client(client)
        client.get_transport().set_keepalive(15)
        return client
    except TransferError:
        client.close();raise
    except paramiko.AuthenticationException:
        client.close();raise TransferError('Войти на сервер не удалось. Проверь адрес, логин, пароль или SSH-ключ',code='ssh_authentication_failed') from None
    except paramiko.BadHostKeyException:
        client.close();raise TransferError('Ключ сервера изменился. Сначала проверь подключение заново',code='ssh_host_key_changed') from None
    except Exception:
        client.close();raise TransferError('Войти на сервер не удалось. Проверь адрес, логин, пароль или SSH-ключ',code='ssh_unavailable') from None

def execute(client,command,timeout=30,check=True,input_data=None):
    stdin,out,_=client.exec_command(command,timeout=timeout)
    if input_data is not None:
        stdin.write(input_data);stdin.flush();stdin.channel.shutdown_write()
    channel=out.channel;values=[];errors=[];total=0;deadline=time.monotonic()+timeout
    while not channel.exit_status_ready() or channel.recv_ready() or channel.recv_stderr_ready():
        if time.monotonic()>deadline:
            channel.close();raise TransferError('Сервер не закончил этап переноса вовремя. Проверь его перед повтором; местные данные сохранены')
        if channel.recv_ready():
            packet=channel.recv(65536);values.append(packet);total+=len(packet)
            if total>4*1024*1024:values=values[-4:];total=sum(map(len,values))
        if channel.recv_stderr_ready():
            errors.append(channel.recv_stderr(65536));errors=errors[-4:]
        time.sleep(.02)
    value=b''.join(values).decode('utf-8','replace');error=b''.join(errors).decode('utf-8','replace')
    code=channel.recv_exit_status()
    if check and code:raise TransferError('Сервер не выполнил этап переноса. Данные оставлены на месте; проверь подключение и повтори')
    return code,value,error

def probe(raw,config_path=None):
    host,port,login=parameters(raw)
    target=destination(raw);directory=shlex.quote(target['directory']);container=shlex.quote(target['container'])
    transport=None
    try:
        transport=paramiko.Transport((host,port))
        transport.start_client(timeout=15);key=transport.get_remote_server_key();seen=fingerprint(key)
    except Exception:raise TransferError('Сервер не отвечает по SSH. Проверь адрес и порт') from None
    finally:
        if transport:transport.close()
    if raw.get('fingerprint') and raw['fingerprint']!=seen:
        raise TransferError('Отпечаток SSH-сервера изменился. Проверь сервер; прежнее подключение не использовано')
    row=saved_transfer(config_path) if config_path else {}
    continuing=_outbound(row)
    if continuing and not same_destination(row,{**raw,'fingerprint':seen}):
        raise TransferError('Есть незавершённый перенос. Проверь адрес, отпечаток и параметры того же сервера.')
    trusted=False
    known=paramiko.HostKeys()
    with contextlib.suppress(OSError):known.load(str(Path.home()/'.ssh/known_hosts'))
    name=host if port==22 else f'[{host}]:{port}'
    if known.lookup(name):trusted=known.check(name,key)
    if not trusted and (raw.get('confirmed_host') is not True or raw.get('fingerprint')!=seen):
        return {'ok':False,'trust_needed':True,'fingerprint':seen,'message':'Сверь отпечаток с панелью сервера и подтверди, что это твой сервер. Пароль ещё не отправлен.'}
    with contextlib.closing(connect({**raw,'fingerprint':seen})) as client:
        root=execute(client,'id -u')[1].strip()=='0'
        if root and execute(client,'command -v python3 >/dev/null && command -v flock >/dev/null',check=False)[0]:
            raise TransferError('Для восстановления установки на сервере нужны python3 и flock (util-linux)')
        if execute(client,f'test "$(realpath -m {directory})" = {directory}',check=False)[0]:
            raise TransferError('Папка установки проходит через ссылку. Выбери отдельный канонический путь')
        os_info=execute(client,'cat /etc/os-release')[1]
        arch=execute(client,'uname -m')[1].strip()
        docker=execute(client,'docker info --format "{{.ServerVersion}}"',check=False)[0]==0
        compose=docker and execute(client,'docker compose version --short',check=False)[0]==0
        exists=execute(client,f'test -e {directory}/helene.json',check=False)[0]==0
        nonempty=execute(client,f'test -d {directory} && test -n "$(ls -A {directory})"',check=False)[0]==0
        # 11.11: ARM64 servers (aarch64) are a supported target, like x64.
        supported=bool(re.search(r'(?m)^ID=(?:"?ubuntu"?|"?debian"?)$',os_info)) and arch in SERVER_ARCHES
        occupied=execute(client,'docker inspect '+container,check=False)[0]==0
        if docker and not occupied:
            occupied=execute(client,'docker inspect '+container+'-updater || docker inspect '+container+'-transfer',check=False)[0]==0
        if docker and not occupied:
            # A different container name does not isolate a Compose project.
            for name in (target['project'],target['project']+'-updater'):
                value=execute(client,'docker ps -aq --filter label=com.docker.compose.project='+name)[1]
                if value.strip():
                    occupied=True
                    break
        resumable=installed=imported=retired=False
        if continuing:
            code,value,_=execute(client,'cat '+directory+'/.window-transfer.json',check=False)
            if code==0:
                try:claim=json.loads(value)
                except ValueError:claim=None
                resumable=(isinstance(claim,dict) and claim.get('id')==row['id']
                           and claim.get('archive_sha')==row['archive_sha']
                           and claim.get('program_sha',row.get('program_sha'))==row.get('program_sha'))
            if resumable and row['phase']!='archive' and docker:
                # The SSH reply can be lost after the installer has completed.
                # Reconnect without running it again or sending an older snapshot.
                code,value,_=execute(client,f'if test -e {directory}/.window-transfer-stopped; then echo retired; else '
                                     f'cat {directory}/.transfer-import.sha256 && '
                                     f'test -s {directory}/data/.serverboot/desk-token && '
                                     'docker inspect -f "{{.State.Running}}" '+container+' '+container+'-updater; fi',check=False)
                retired=value.strip()=='retired'
                imported=value.split()[:1]==[row['archive_sha']]
                installed=code==0 and value.split()==[row['archive_sha'],'true','true']
        suffix=format(target['port'],'04X')
        port_busy=execute(client,"if command -v ss >/dev/null 2>&1; then ss -ltnH 'sport = :"+str(target['port'])+"'; else test -r /proc/net/tcp && awk 'NR>1 && $2 ~ /:"+suffix+"$/ && $4==\"0A\" {print}' /proc/net/tcp /proc/net/tcp6; fi",check=False)
        if port_busy[0]!=0:raise TransferError('Не удалось проверить занятость порта: на сервере нужен ss (iproute2)')
        port_busy=bool(port_busy[1].strip())
        if continuing and row['phase']=='archive' and not (exists or nonempty or occupied or port_busy):
            # The local fence precedes SFTP, hence there may be no remote claim yet.
            resumable=True

    okay=root and arch in SERVER_ARCHES and (supported or docker and compose)
    message='Сервер готов к переносу.' if okay else 'Для автоматической установки нужен администратор сервера Ubuntu/Debian x64 или ARM64.'
    if continuing and not resumable:
        okay=False;message='Квитанция сервера не совпала с местной. Установка не заменена; проверь сервер.'
    if (nonempty or occupied or port_busy) and not resumable:
        okay=False;message='Папка, контейнер или порт уже заняты. Укажи отдельные параметры установки; существующие данные не изменены.'
    if port_busy and not resumable and not exists:
        okay=False;message='Порт Hélène на этом сервере занят другой программой. Выбери другой сервер или освободи выбранный порт в его панели.'
    if occupied and not exists and not resumable:
        okay=False;message='Имя контейнера Hélène уже занято другой установкой. Она не изменена; выбери другой сервер.'
    # A port or destination may have become busy after an interrupted SFTP.
    # The pinned SSH session can still confirm that no installer was started.
    recoverable=root and (resumable or (continuing and row['phase']=='archive' and not exists))
    if retired:
        okay=resumable=False
        message='Сервер закрыт для запуска. Заверши возврат или подтверди остановку серверной копии.'
    return {'ok':okay,'fingerprint':seen,'trusted':trusted,'root':root,'docker':docker and compose,
            'supported':supported,'existing':exists,'resumable':resumable,'installed':installed,'message':message,'arch':arch,
            'imported':imported,'recoverable':recoverable,
            'occupied':bool(nonempty or occupied or port_busy)}

def digest(path):
    value=hashlib.sha256()
    with path.open('rb') as data:
        for block in iter(lambda:data.read(1024*1024),b''):value.update(block)
    return value.hexdigest()

SERVER_ARCHES=('x86_64','aarch64')


def _check_importer(roots, *, recover=False):
    """The kit uses the profile's own app and core, not necessarily this window's."""
    import ast
    from localharness import life_storage
    try:
        if life_storage.check_portable(roots['data'], roots['code'], recover=recover) == 'off':
            return
        harness = roots['application'] / 'localharness'
        source = ast.parse((harness / 'carry.py').read_bytes())
        schemas = [ast.literal_eval(node.value) for node in source.body if isinstance(node, ast.Assign)
                   for name in node.targets if isinstance(name, ast.Name) and name.id == 'LIFE_SCHEMA']
        if schemas == [carry.LIFE_SCHEMA] and all((harness / name).is_file() for name in ('life_storage.py', 'runner.py')):
            return
    except (OSError, RuntimeError, SyntaxError, ValueError) as error:
        raise TransferError('Не удалось проверить совместимость памяти Life с программой для сервера. '
                            'Проверь память и версию программы агента перед переносом.') from error
    raise TransferError('Программа агента не поддерживает перенос памяти Life. Сначала обнови её.')


def make_program(root:Path,path:Path,*,arch:str='x86_64', profile_roots=None):
    allowed=('app','tree','server','requirements.txt','helene-build.json')
    sources = {name: root / name for name in allowed}
    if profile_roots is not None:
        sources.update(tree=profile_roots['code'], app=profile_roots['application'])
    if any(not source.exists() for source in sources.values()):raise TransferError('В поставке нет полного комплекта для сервера. Скачай полную Windows-поставку Hélène')
    def include(info):
        if info.issym() or info.islnk() or any(part in ('.git','__pycache__','node_modules','target') or part=='.env' or part.startswith('.env.') for part in Path(info.name).parts):return None
        return info
    with tarfile.open(path,'w:gz') as target:
        for name, source in sources.items():
            target.add(source, arcname=name, filter=include)
        legacy=root/'helene-relay'
        # The legacy relay binary in a desktop delivery is x86-64 Linux. An ARM64 server
        # gets no foreign binary: the server image builds natively; only the ChatGPT
        # subscription relay needs a native ARM build (server-linux-arm64 delivery).
        if arch=='x86_64' and legacy.is_file() and legacy.read_bytes()[:4]==b'\x7fELF':target.add(legacy,arcname='helene-relay',filter=include)

def kit_signature(path):
    rows=[]
    with tarfile.open(path) as kit:
        for info in kit:
            if info.isfile():
                with kit.extractfile(info) as stream:
                    rows.append((info.name,info.mode,hashlib.file_digest(stream,'sha256').hexdigest()))
    return hashlib.sha256(json.dumps(sorted(rows)).encode()).hexdigest()

def install_docker(client):
    # Official apt repository. Never uninstall/replace an existing Docker installation.
    script='''set -eu
if command -v docker >/dev/null 2>&1; then exit 30; fi
. /etc/os-release
case "$ID" in ubuntu|debian) ;; *) exit 31;; esac
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y ca-certificates curl
install -m 0755 -d /etc/apt/keyrings
curl -fsSL "https://download.docker.com/linux/$ID/gpg" -o /etc/apt/keyrings/docker.asc
chmod a+r /etc/apt/keyrings/docker.asc
printf 'Types: deb\nURIs: https://download.docker.com/linux/%s\nSuites: %s\nComponents: stable\nArchitectures: %s\nSigned-By: /etc/apt/keyrings/docker.asc\n' "$ID" "${UBUNTU_CODENAME:-$VERSION_CODENAME}" "$(dpkg --print-architecture)" >/etc/apt/sources.list.d/docker.sources
apt-get update
apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
systemctl start docker
'''
    execute(client,'sh -c '+shlex.quote(script),timeout=1200)

def require_cold(config_path,config):
    if not owner_stop.stopped():raise TransferError('Сначала включи Stop в приложении; перенос не возобновляет агента')
    tree=carry.tree_of(config_path,config)
    holder=boot._read_lock(boot.tree_lock_path(tree))
    if boot._lock_is_live(holder):raise TransferError('Местный агент ещё работает. Сначала останови его в окне и повтори перенос')

@contextlib.contextmanager
def snapshot_custody(config_path,config):
    """Hold the runner's own tree lease until the durable VPS fence is saved."""
    tree=carry.tree_of(config_path,config);path=boot.tree_lock_path(tree)
    busy=boot.claim_tree(tree,role='server-transfer')
    if busy:raise TransferError('Память занята другим процессом; архив переноса не начат')
    token=boot._LOCK.get('token')
    try:
        holder=boot._read_lock(path)
        if not token or boot._LOCK.get('path')!=path or holder.get('token')!=token or holder.get('pid')!=os.getpid() or not holder.get('birth'):
            raise TransferError('Не подтверждено владение памятью; архив переноса не начат')
        yield
    finally:
        if token and boot._LOCK.get('path')==path and boot._LOCK.get('token')==token:boot.release_tree()

def run(raw,config_path:Path,program:Path):
    with custody(config_path),phone_custody(config_path):return _run(raw,config_path,program)


# Executed by the host Python. Publish the entire kit before claiming the
# destination. No SFTP stream ever writes into a directory an installer can
# already be reading, even if an earlier SSH session outlives its client.
_PUBLISH = '''
import json, os, sys
from pathlib import Path
root, stage, claim = Path(sys.argv[1]), Path(sys.argv[2]), json.loads(sys.argv[3])
def sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)
def require(ok):
    if not ok: raise ValueError('Transfer ownership mismatch')
require(root.resolve() == root and stage.resolve() == stage)
if len(sys.argv) > 4:
    work = Path(sys.argv[4])
    require(not stage.exists() and work.resolve() == work)
    with (work / 'claim.json').open('x') as out:
        json.dump(claim, out); out.flush(); os.fsync(out.fileno())
    sync(work)
    work.rename(stage)
    sync(stage.parent)
record = stage / 'claim.json'
require(not record.is_symlink() and json.loads(record.read_text()) == claim)
root.mkdir(mode=0o700, exist_ok=True)
marker = root / '.window-transfer.json'
if not marker.exists():
    require(not any(root.iterdir()))
    os.link(record, marker)
    sync(root); sync(root.parent)
require(not marker.is_symlink() and json.loads(marker.read_text()) == claim)
'''


def _upload(client, directory, stage, row, kit, archive):
    claim={k:row[k] for k in ('id','archive_sha','program_sha')}
    publish='umask 077; python3 -I -c '+shlex.quote(_PUBLISH)+' '+shlex.join([directory,stage,json.dumps(claim)])
    # A previous attempt could have published the stage and then lost the
    # reply before the desktop journal advanced. Finish only the claim.
    if execute(client,'if test -e '+stage+'; then echo present; fi')[1].strip()=='present':
        execute(client,publish)
        return
    work=stage+'.part-'+secrets.token_hex(8)
    execute(client,f'umask 077; mkdir -p {shlex.quote(directory.rsplit("/",1)[0])} && mkdir -m 700 {work}')
    with client.open_sftp() as sftp:
        if hasattr(sftp,'get_channel'):sftp.get_channel().settimeout(120)
        sftp.put(str(kit),work+'/program.tar.gz')
        sftp.put(str(archive),work+'/agent.zip')
    for expected,remote in ((digest(kit),work+'/program.tar.gz'),(row['archive_sha'],work+'/agent.zip')):
        reported=execute(client,'sha256sum '+shlex.quote(remote),timeout=1200)[1].split()
        if not reported or reported[0]!=expected:
            raise TransferError('Архив при передаче повредился. Установка не начата; повтори перенос')
    execute(client,f'mkdir {work}/program && tar -xzf {work}/program.tar.gz -C {work}/program && sync -f {work}',timeout=1200)
    execute(client,publish+' '+work)


def _run(raw,config_path:Path,program:Path):
    from localharness.config_transaction import transaction
    from localharness.standalone_relay import audio_enabled
    target=destination(raw);directory=target['directory']
    token_path=directory+'/data/.serverboot/desk-token'
    config=carry._read_config(config_path)
    receipt=carry.tree_of(config_path,config)/'memory/.state/server-transfer.json'
    if config.get('mode')=='remote':raise TransferError('Этот агент уже на сервере. Подключи окно к нему или выполняй перенос с его компьютера')
    if config.get('return_pending'):raise TransferError('Сначала заверши возврат и возобнови местного агента отдельной командой.')
    row=saved_transfer(config_path)
    continuing=_outbound(row)
    require_cold(config_path,config)
    tg=config.get('telegram') or {}
    if not tg.get('bot_token') or not str(tg.get('owner_id') or '').isdigit():
        raise TransferError('Сначала подключи своего Telegram-бота и ID владельца: его кнопка поможет окну находить сервер после перезапуска')
    checked=probe(raw,config_path)
    if not checked.get('ok') or checked.get('trust_needed'):raise TransferError(checked['message'])
    if checked.get('existing') and not checked.get('resumable'):raise TransferError('На сервере уже есть Hélène. Подключись к ней кнопкой «Сервер уже работает»; существующий агент не заменён')
    if not checked.get('docker') and not raw.get('install_docker'):raise TransferError('Для переноса требуется подготовить Docker. Разреши приложению сделать это в шаге подключения')
    expected=json.loads((program/'helene-build.json').read_text(encoding='utf-8-sig')).get('version')
    if checked.get('arch')=='aarch64' and not checked.get('installed') and (
            (config.get('relay') or {}).get('enabled') or (config.get('images') or {}).get('enabled') is True
            or audio_enabled(config) or (config.get('model') or {}).get('framework')=='chatgpt'):
        raise TransferError('Для выбранной модели, изображений или голоса нужен Relay. В этой поставке он только для x64. '
                            'Выбери x64-сервер или отключи функции Relay перед переносом на ARM.')
    if row.get('phase')=='server-stopped':
        if same_destination(row,{**raw,'fingerprint':checked['fingerprint']}):
            raise TransferError('Этот перенос закрыт для возврата. Для нового переноса выбери отдельную папку/проект; прежний архив и серверные данные сохраняются')
        _write_receipt(receipt.parent/'server-transfer-history'/(row['id']+'.json'),row)
        row={}
    if continuing and not same_destination(row,{**raw,'fingerprint':checked['fingerprint']}):
        raise TransferError('Есть незавершённый перенос на другой сервер. Сначала продолжи его: так не появится второй работающий агент')
    reconnect=continuing and checked.get('installed')
    # A committed installation with a failed container needs the idempotent
    # installer, not another upload. Never reimport after a lost commit marker.
    committed=continuing and row['phase'] in ('connecting','ready')
    if committed and not checked.get('imported'):
        legacy=re.fullmatch(r'(\d+)\.(\d+)\.\d+',str(row.get('version') or ''))
        if not legacy or tuple(map(int,legacy.groups()))>=(3,9):
            raise TransferError('Сервер не подтвердил импорт. Повторный запуск и замена данных отменены.')
        reconnect=True  # legacy transfers predate the import marker; connect only
    from localharness.carry_scope import program_roots
    if not reconnect and not committed:
        roots = program_roots(config_path, config, program)
    if continuing:
        archive=Path(row['archive'])
        if not reconnect and not committed:
            if row.get('version')!=expected:raise TransferError('Перенос начат другой версией приложения. Подключись к уже перенесённому серверу; его данные не заменены')
            if not archive.is_file() or digest(archive)!=row.get('archive_sha'):raise TransferError('Сохранённый архив переноса не найден или изменён. Сервер и местная память оставлены на месте')
            _check_importer(roots)
    else:
        require_cold(config_path,config)
        with transaction(config_path), snapshot_custody(config_path,config):
            if carry._read_config(config_path)!=config:raise TransferError('Настройки изменились. Открой перенос заново.')
            archive_root=receipt.parent/'server-transfer-archives'/secrets.token_hex(12)
            archive_root.mkdir(parents=True,mode=0o700)
            projects=chosen_projects(config_path,raw.get('projects') or [])
            # A peer can leave before the next desktop restart. Establish its
            # identity under the same writer leases as the outgoing snapshot.
            from localharness import desktop_layout, portable_profile
            if desktop_layout.portable(program):
                portable_profile._identity(carry.tree_of(config_path,config), None, {}, strict=True)
            archive=Path(carry.export(config_path,archive_root/('agent-'+secrets.token_hex(12)+'.zip'),preserve_phone_lease=True,projects=projects,program=program)['archive'])
            # carry.export already recovered the database under both writer leases.
            _check_importer(roots)
            row={'id':secrets.token_hex(12),'destination':list(parameters(raw)),'fingerprint':checked['fingerprint'],
                 'archive':str(archive),'archive_sha':digest(archive),'version':expected,'phase':'archive','deployment':target}
            _write_receipt(receipt,row)
    stage=directory+'.transfer-'+row['id']
    with contextlib.closing(connect({**raw,'fingerprint':checked['fingerprint']})) as client:
        if not reconnect and not committed:
            if not checked['docker']:install_docker(client)
            with tempfile.TemporaryDirectory(prefix='helene-server-kit-') as temporary:
                kit = Path(temporary) / 'program.tar.gz'
                make_program(program, kit, arch=checked.get('arch') or 'x86_64', profile_roots=roots)
                signature=kit_signature(kit)
                if row.get('program_sha') and row['program_sha']!=signature:
                    raise TransferError('Исходники программы изменились после начала переноса. Сохранённая серверная установка не заменена')
                if not row.get('program_sha'):
                    row['program_sha']=signature;_write_receipt(receipt,row)
                if row['phase']=='archive':
                    _upload(client,directory,stage,row,kit,archive)
                    row['phase']='installing';_write_receipt(receipt,row)
        if not reconnect:
            environment={'HELENE_DIR':directory,'HELENE_PROJECT':target['project'],'HELENE_CONTAINER':target['container'],
                         'HELENE_PORT':str(target['port']),'HELENE_AUTOMATIC_CONNECTION':'1',
                         'HELENE_TRANSFER_ID':row['id'],'HELENE_ARCHIVE_SHA':row['archive_sha']}
            command=f'cd {stage}/program && '+ ' '.join(k+'='+shlex.quote(v) for k,v in environment.items())+f' sh server/install.sh {stage}/agent.zip'
            execute(client,command,timeout=2400)
        if row['phase']=='installing':
            row['phase']='connecting';_write_receipt(receipt,row)
        token=execute(client,f'cat {token_path}')[1].strip()
        version=json.loads(execute(client,f'cat {directory}/helene-build.json')[1]).get('version')
    if (reconnect or committed) and checked.get('imported') and version:
        expected=version  # the verified server may have updated since departure
    if version!=expected:raise TransferError('На сервере обнаружена другая версия. Местная память сохранена; проверь сервер перед подключением')
    # Give the owner menu time to acquire its current automatic HTTPS address.
    for _ in range(30):
        try:
            base=remote_locator.locate({**config,'key':token})
            request=urllib.request.Request(base+'/api/state',headers={'Authorization':'Bearer '+token})
            state=remote_locator.read(request)
            supervisor=remote_locator.read(urllib.request.Request(base+'/api/supervisor',headers={'Authorization':'Bearer '+token}))
            panic=remote_locator.read(urllib.request.Request(base+'/api/panic',headers={'Authorization':'Bearer '+token}))
            if accepted(state,supervisor,panic,expected):
                row.pop('return_offline',None)
                row['phase']='ready';_write_receipt(receipt,row)
                return {'ok':True,'base':base,'key':token,'version':version,'archive':str(archive),'server_locator':'telegram-menu','stopped':panic.get('stopped') is True}
        except Exception:pass
        time.sleep(2)
    raise TransferError('Перенос завершён, но защищённое подключение ещё не подтвердилось. Не запускай местного агента одновременно: проверь сервер и повтори подключение')

def recover_local(raw,config_path):
    """Explicitly stop this transfer's two containers; retain every byte.

    The local owner must still choose Resume separately. Failure or uncertainty
    keeps the durable local fence. Credentials and host pin are checked anew.
    """
    with custody(config_path):
        receipt=receipt_path(config_path)
        row=saved_transfer(config_path)
        if not _outbound(row):raise TransferError('Нет открытого переноса для остановки серверной копии.')
        if not row.get('fingerprint') or not same_destination(row,raw):raise TransferError('Укажи тот же сервер, отпечаток и параметры сохранённого переноса')
        helper=next((p for p in (Path(__file__).resolve().parents[1]/'server/transfer_recover.py',Path(__file__).resolve().parents[2]/'server/transfer_recover.py') if p.is_file()),None)
        if helper is None:raise TransferError('В поставке нет помощника восстановления VPS')
        with contextlib.closing(connect(raw)) as client:
            identity={k:row[k] for k in ('id','archive_sha','phase','deployment') if k in row}
            unclaimed=False
            if row['phase']=='archive':
                # The installing receipt always precedes the first command.
                # Don't even create .install.lock in somebody else's folder.
                directory=destination(raw)['directory']
                claim=directory+'/.window-transfer.json'
                unclaimed=execute(client,f'test ! -e {claim} && test ! -L {claim} && test ! -e {directory}/helene.json',check=False)[0]==0
            if not unclaimed:
                _,value,_=execute(client,'python3 -I -c '+shlex.quote(helper.read_text(encoding='utf-8'))+' '+shlex.quote(json.dumps(identity)),timeout=240)
                reply=json.loads(value)
                if reply.get('ok') is not True:raise TransferError(reply.get('message') or 'Сервер не подтвердил остановку. Местный Stop сохранён')
        row['phase']='server-stopped';_write_receipt(receipt,row)
        return {'ok':True,'message':'Серверная копия остановлена, все данные сохранены. Местная копия содержит снимок до переноса; возобнови её отдельной командой только если это нужная память.'}

def main():
    parser=argparse.ArgumentParser();parser.add_argument('action',choices=('probe','run','recover-local','locate','status','telegram-check'));parser.add_argument('--config',required=True);parser.add_argument('--program',required=True)
    args=parser.parse_args()
    try:
        payload=sys.stdin.read(32769)
        if len(payload.encode('utf-8'))>32768:raise TransferError('Данные подключения слишком велики')
        raw=json.loads(payload or '{}')
        if not isinstance(raw,dict):raise TransferError('Не удалось прочитать настройки подключения')
        if args.action=='probe':result=probe(raw,Path(args.config))
        elif args.action=='run':result=run(raw,Path(args.config),Path(args.program))
        elif args.action=='recover-local':result=recover_local(raw,Path(args.config))
        elif args.action=='status':result=status(Path(args.config))
        elif args.action=='telegram-check':result=check_telegram(json.loads(Path(args.config).read_text(encoding='utf-8-sig')))
        else:result={'ok':True,'base':remote_locator.locate(json.loads(Path(args.config).read_text(encoding='utf-8-sig')))}
    except TransferError as error:result={'ok':False,'message':str(error),'local_data_kept':True}
    except Exception:result={'ok':False,'message':'Подключение или перенос прервался. Местные данные сохранены; проверь сервер перед повтором.','local_data_kept':True}
    print(json.dumps(result,ensure_ascii=False),flush=True)

if __name__=='__main__':main()
