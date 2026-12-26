"""Matrix login coordination. A trusted host supplies the private vault and the
non-redirecting client. Neither the UI nor a tool receives credential material.
"""
import base64
import hashlib
import re
import secrets
import threading
import time
from urllib.parse import urlsplit
from . import matrix_store as store

def origin(value):
    p=urlsplit(value)
    if (p.scheme!='https' or not p.hostname or p.username or p.password or p.query or p.fragment
        or p.path not in ('','/') or '\\' in value or any(ch.isspace() for ch in value)):
        raise ValueError('Invalid Matrix origin')
    return 'https://'+p.netloc.lower()

def scoped(base,url):
    parsed=urlsplit(url)
    return (parsed.scheme+'://'+parsed.netloc.lower()==base and not parsed.username
            and not parsed.password and not parsed.fragment and '\\' not in url)

class Auth:
    """One-use challenges. Roles and allowed account references are host supplied."""
    def __init__(self,tree,*,vault,remote,authorize,guard,clock=time.monotonic):
        self.tree,self.vault,self.remote=tree,vault,remote
        self.authorize,self.guard,self.clock=authorize,guard,clock
        self.pending={}
        self.lock=threading.RLock()

    def begin(self,caller,account_ref,method,*,callback=''):
        self.guard()
        server,mxid=self.authorize(caller,account_ref)
        server=origin(server)
        if not re.fullmatch(r'@[^\s/]+:[^\s/]+',mxid):
            raise ValueError('Invalid MXID')
        caps=self.remote.discover(server)
        if origin(caps['homeserver'])!=server:
            raise PermissionError('Homeserver requires separate confirmation')
        flow=secrets.token_urlsafe(24)
        state=secrets.token_urlsafe(24)
        verifier=secrets.token_urlsafe(48)
        device=secrets.token_hex(12)
        context=(caller,account_ref,server,mxid,flow,device)
        result=dict(flow_id=flow,server=server,method=method,expires_in=300)
        allowed={row.get('type') for row in caps.get('flows',[])}
        if method=='oauth':
            issuer=origin(caps['issuer'])
            if issuer!=server or not callback or not self.remote.approved_callback(callback):
                raise PermissionError('Unconfirmed callback or issuer')
            challenge=base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            link=self.remote.authorization_url(server,callback,state,challenge,'S256',device)
        elif method=='sso' and 'm.login.sso' in allowed:
            if not callback or not self.remote.approved_callback(callback):
                raise PermissionError('Unconfirmed callback')
            link=self.remote.sso_url(server,callback,state)
        elif method=='password' and 'm.login.password' in allowed:
            link=None
        else:
            raise PermissionError('Login method unavailable')
        if link:
            if not scoped(server,link):
                raise PermissionError('Unconfirmed authorization address')
            result['browser_url']=link
        with self.lock:
            self.pending={i:v for i,v in self.pending.items() if v['until']>self.clock() and v['ctx'][:2]!=(caller,account_ref)}
            self.pending[flow]=dict(ctx=context,method=method,callback=callback,
                                    state=state,verifier=verifier,until=self.clock()+300)
        return result

    def _flow(self,caller,account_ref,flow_id):
        f=self.pending.get(flow_id)
        if not f or f['ctx'][:2]!=(caller,account_ref) or self.clock()>=f['until']:
            raise PermissionError('Unavailable login attempt')
        server,mxid=self.authorize(caller,account_ref)
        if f['ctx'][2:4]!=(origin(server),mxid):
            raise PermissionError('Account changed')
        return f

    def cancel(self,caller,account_ref,flow_id):
        with self.lock:
            self._flow(caller,account_ref,flow_id)
            self.pending.pop(flow_id)
        return {'state':'cancelled'}

    def finish(self,caller,account_ref,flow_id,credential_ref,*,state='',callback=''):
        self.guard()
        with self.lock:
            f=self._flow(caller,account_ref,flow_id)
            ctx=f['ctx']
            if f['method']!='password' and (not secrets.compare_digest(state,f['state']) or callback!=f['callback']):
                raise PermissionError('Invalid login callback')
            self.pending.pop(flow_id)
        server,mxid,device=ctx[2],ctx[3],ctx[5]
        try:
            secret=self.vault.take(ctx,credential_ref)
            token=self.remote.exchange(server,mxid,device,f['method'],secret,
                verifier=f['verifier'] if f['method']=='oauth' else '',callback=callback)
            got=self.remote.whoami(server,token)
        except Exception:
            raise PermissionError('Matrix login failed') from None
        if got.get('user_id')!=mxid or got.get('device_id')!=device:
            raise PermissionError('Unconfirmed user or device')
        self.guard()
        allowed=self.authorize(caller,account_ref)
        if (origin(allowed[0]),allowed[1])!=(server,mxid) or self.clock()>=f['until']:
            raise PermissionError('Login authorization expired')
        self.vault.store((account_ref,server,mxid,device),token)
        a=store.register(self.tree,server,mxid,device)
        return dict(account=a,device=device,mxid=mxid,state='connected',verified=False)

    def logout(self,caller,account_ref):
        server,mxid=self.authorize(caller,account_ref)
        server=origin(server)
        a=store.digest(server,mxid)
        with store.db(self.tree) as db:
            device=store.account(db,a)['device']
        ref=(account_ref,server,mxid,device)
        try:
            self.remote.logout(server,self.vault.get(ref))
        except Exception:
            raise RuntimeError('Matrix logout unconfirmed') from None
        self.vault.delete(ref)
        store.disconnect(self.tree,a)
        return dict(state='disconnected')
