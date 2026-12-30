from pathlib import Path as P
import subprocess as sp,hashlib,json,zipfile,shutil,concurrent.futures as cf
repo='josephsteuerjr/praxis';api='repos/'+repo+'/';rid=503409937;tag='v3.9.0';source='Helene-3.9.0-source.zip';pin=json.loads(P('pin.json').read_bytes());commit=pin['commit'];expected=pin['assets']
def get(path):return json.loads(sp.check_output(['gh','api',api+path]))
def guard():
 r=get('releases/'+str(rid));assert r['id']==rid and r['draft'] and not r['prerelease'] and not r['published_at'] and r['target_commitish']==commit and r['tag_name']==tag
 assert get('git/ref/heads/codex/helene-390-3012')['object']['sha']==commit and get('releases/latest')['id']==500995346
 assert get('git/ref/heads/main')['object']['sha']=='1baad3bdf2ed74ecdfe49165e7a6058e72a6737c'
 assert pin['id']==rid and hashlib.sha256(r['body'].encode()).hexdigest()==pin['body'] and r['name']==pin['name']
 items={a['name']:a for a in r['assets']};assert len(items)==len(r['assets'])
 for name,a in items.items():assert a['state']=='uploaded' and a['size']==expected[name]['size'] and a['digest']=='sha256:'+expected[name]['sha256'],name
 return items
def sha(p):
 with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def verify(p):assert p.stat().st_size==expected[p.name]['size'] and sha(p)==expected[p.name]['sha256'],p.name
def fetch(t):
 r=pin['inputs'][t];file=P(t+'.artifact');asset=r['asset'];assert P(asset).name==asset and asset.startswith('Helene-3.9.0') and asset.endswith('.zip')
 with file.open('xb') as dest:sp.run(['gh','api','repos/josephsteuerjr/helene-builders/actions/artifacts/'+str(r['id'])+'/zip'],check=True,stdout=dest)
 assert file.stat().st_size==r['bytes'] and sha(file)==r['sha256']
 with zipfile.ZipFile(file) as z:
  assert len(z.namelist())==4 and set(z.namelist())=={source,asset,t+'.json',t+'-native.json'}
  rec=json.loads(z.read(t+'.json'));assert rec['target']==t and rec['source_commit']==commit and rec['asset']==asset and rec['sha256']==expected[asset]['sha256']
  assert hashlib.sha256(z.read(source)).hexdigest()==expected[source]['sha256']
  for name in ([asset,source] if t=='server-linux-arm64' else [asset]):
   with z.open(name) as src,P(name).open('xb') as dst:shutil.copyfileobj(src,dst,1<<20)
   verify(P(name))
 print('Verified',t,flush=True)
assert len(expected)==15 and len(pin['inputs'])==6
guard()
with cf.ThreadPoolExecutor(3) as ex:list(ex.map(fetch,pin['inputs']))
sums=b''
for name in sorted(n for n in expected if n.endswith('.zip')):
 line=(expected[name]['sha256']+'  '+name+'\n').encode('ascii');P(name+'.sha256').write_bytes(line);sums+=line
P('SHA256SUMS').write_bytes(sums)
for name in expected:verify(P(name))
print('Sealed all 15 files',flush=True)
seen=guard();missing=sorted(set(expected)-set(seen))
if missing:
 sp.run(['gh','release','upload',tag,'--repo',repo,*missing],check=True)
assert set(guard())==set(expected);print('Verified all GitHub draft assets by digest and size')
