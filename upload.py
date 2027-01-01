from pathlib import Path as P
if not __debug__: raise RuntimeError('Assertions required')
import subprocess as sp,hashlib,json,zipfile,shutil,concurrent.futures as cf,sys,os
repo='josephsteuerjr/praxis';api='repos/'+repo+'/';rid=506452210;tag='v4.0.4';source='Helene-4.0.4-source.zip';pin=json.loads(P('pin.json').read_bytes());commit=pin['commit'];expected=pin['assets']
def get(path):return json.loads(sp.check_output(['gh','api',api+path]))
def guard():
 r=get('releases/'+str(rid));assert r['id']==rid and r['draft'] and not r['prerelease'] and not r['published_at'] and r['target_commitish']==commit and r['tag_name']==tag
 latest=get('releases/latest')
 prev=pin['previous'];assert get('git/ref/heads/'+pin['branch'])['object']['sha']==commit
 assert latest['id']==prev['id'] and latest['tag_name']==prev['tag'] and not latest['draft'] and not latest['prerelease'] and latest['published_at']
 assert get('git/ref/tags/'+prev['tag'])['object']['sha']==latest['target_commitish']==prev['commit']
 donor,=[a for a in latest['assets'] if a['name']==prev['asset']['name']];assert all(donor[k]==v for k,v in prev['asset'].items())
 assert not any(t['ref']=='refs/tags/'+tag for t in get('git/matching-refs/tags/'+tag))
 assert get('git/ref/heads/main')['object']['sha']==pin['main']
 assert pin['id']==rid and hashlib.sha256(r['body'].encode()).hexdigest()==pin['body'] and r['name']==pin['name']
 items={a['name']:a for a in r['assets']};assert len(items)==len(r['assets'])
 for name,a in items.items():assert a['state']=='uploaded' and a['size']==expected[name]['size'] and a['digest']=='sha256:'+expected[name]['sha256'],name
 return items
def sha(p):
 with p.open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()
def verify(p):assert p.stat().st_size==expected[p.name]['size'] and sha(p)==expected[p.name]['sha256'],p.name
def fetch(t):
 r=pin['inputs'][t];file=P(t+'.artifact');asset=r['asset'];assert P(asset).name==asset and asset.startswith('Helene-4.0.4') and asset.endswith('.zip')
 with file.open('xb') as dest:sp.run(['gh','api','repos/josephsteuerjr/helene-builders/actions/artifacts/'+str(r['id'])+'/zip'],check=True,stdout=dest)
 assert file.stat().st_size==r['bytes'] and sha(file)==r['sha256']
 with zipfile.ZipFile(file) as z:
  assert len(z.namelist())==4 and set(z.namelist())=={source,asset,t+'.json',t+'-native.json'}
  rec=json.loads(z.read(t+'.json'));assert rec['target']==t and rec['source_commit']==commit and rec['asset']==asset and rec['sha256']==expected[asset]['sha256']
  assert hashlib.sha256(z.read(source)).hexdigest()==expected[source]['sha256']
  for name in ([asset,source] if t=='server-linux-arm64' else [asset]):
   with z.open(name) as src,P(name).open('xb') as dst:shutil.copyfileobj(src,dst,1<<20)
   verify(P(name))
 file.unlink()  # Runner scratch only, after the entire pinned input has been checked.
 print('Verified',t,flush=True)
assert len(expected)==25 and len(pin['inputs'])==6
if sys.argv[1:]==['fetch']:
 guard()
 with cf.ThreadPoolExecutor(3) as ex:list(ex.map(fetch,pin['inputs']))
 sys.exit(0)
if sys.argv[1:]==['repack']:
 assert 'GH_TOKEN' not in os.environ and 'GITHUB_TOKEN' not in os.environ
 manual = [n for n in expected if n.startswith('Portable-') and n.endswith('.zip')]
 assert len(manual)==5
 for name in sorted(manual):
  canonical=P(name.removeprefix('Portable-'));verify(canonical)
  env={k:v for k,v in os.environ.items() if k.upper() in ('SYSTEMROOT','WINDIR','TEMP','TMP')}
  sp.run([sys.executable,'-IB','portable_folder.py',canonical],check=True,env=env)
  verify(P(name))
 sys.exit(0)
assert sys.argv[1:]==['upload']
sums=b''
for name in sorted(n for n in expected if n.endswith('.zip')):
 line=(expected[name]['sha256']+'  '+name+'\n').encode('ascii');P(name+'.sha256').write_bytes(line);sums+=line
P('SHA256SUMS').write_bytes(sums)
for name in expected:verify(P(name))
print('Sealed all 25 files',flush=True)
seen=guard();missing=sorted(set(expected)-set(seen))
def upload(name):
 # Bind to this exact draft ID, stream known-length bytes (no redirects).
 import http.client,os,urllib.parse
 http=http.client.HTTPSConnection('uploads.github.com',timeout=600)
 try:
  with P(name).open('rb') as f:
   http.request('POST','/'+api+'releases/'+str(rid)+'/assets?name='+urllib.parse.quote(name,safe=''),body=f,headers={
    'User-Agent':'Helene-draft-stager','Authorization':'Bearer '+os.environ['GH_TOKEN'],
    'Content-Length':str(P(name).stat().st_size),'Content-Type':'application/octet-stream'})
   response=http.getresponse()
   assert response.status==201,(name,response.status)
   item=json.load(response)
 finally:http.close()
 assert item['name']==name and item['state']=='uploaded' and item['digest']=='sha256:'+expected[name]['sha256']
if missing:
 with cf.ThreadPoolExecutor(3) as ex:list(ex.map(upload,missing))
assert set(guard())==set(expected);print('Verified all GitHub draft assets by digest and size')
