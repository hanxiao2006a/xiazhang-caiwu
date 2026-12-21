# 夏种财务 管理员版服务器 (Python 标准库, 无第三方依赖)
import json, os, sys, time, hashlib, secrets, threading, mimetypes, base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

APP_VERSION = 'v0.5.8'

BASE = os.path.dirname(os.path.abspath(sys.executable if getattr(sys,'frozen',False) else __file__))
def _writable(d):
    try:
        os.makedirs(d, exist_ok=True)
        t=os.path.join(d,'.wtest'); open(t,'w').write('1'); os.remove(t); return True
    except Exception:
        return False
DATA_DIR = os.path.join(BASE, 'xiazhang-data')
if not _writable(DATA_DIR):
    _alt = os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'), 'XiazhangCaiwu', 'xiazhang-data')
    if _writable(_alt): DATA_DIR = _alt
os.makedirs(os.path.join(DATA_DIR,'files'), exist_ok=True)
DB_FILE = os.path.join(DATA_DIR,'data.json')
UI_FILE = os.path.join(getattr(sys,'_MEIPASS',BASE),'ui.html')
PORT = int(os.environ.get('XZC_PORT','8765'))
lock = threading.Lock()
sessions = {}  # token -> {username, exp}

def hash_pw(p):  # 与前端 hashPass 完全一致: h=5381; h=((h<<5)+h+c)>>>0; base36
    h=5381
    for ch in 'xhcw$'+p:
        h=((h<<5)+h+ord(ch)) & 0xffffffff
    digs='0123456789abcdefghijklmnopqrstuvwxyz'; out=''
    n=h
    while n: out=digs[n%36]+out; n//=36
    return 'h'+(out or '0')

def seed_db():
    def u(name,real,pw,role,perms):
        return {"id":"u"+secrets.token_hex(4),"username":name,"name":real,"pass":hash_pw(pw),
                "passPlain":base64.b64encode(("xzc:"+pw).encode()).decode(),
                "role":role,"enabled":True,"mustChange":True,"perms":perms}
    return {"rev":1,"seq":1,"users":[
        u("hecunzhen","管理员","nanbate1","admin",{"audit":True,"close":True,"export":True,"books":True}),
        u("zhangsan","张三","123456","staff",{"audit":True,"close":False,"export":True,"books":False}),
        u("lisi","李四","123456","staff",{"audit":False,"close":False,"export":False,"books":False})],
        "books":[],"logs":[],"chat":[],"files":[]}

def load_db():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE,encoding='utf-8') as f: return json.load(f)
        except Exception: pass
    db=seed_db(); save_db(db); return db

def save_db(db):
    tmp=DB_FILE+'.tmp'
    with open(tmp,'w',encoding='utf-8') as f: json.dump(db,f,ensure_ascii=False)
    os.replace(tmp,DB_FILE)
    schedule_cache_write()

# ---------- 网盘同步文件夹自动同步 (v0.5.8) ----------
# 字段与 HTML 版 v0.5.4 的 cacheSetup 对齐: syncMode / cloudId / cloudName /
# syncConfirmed / syncFolderNote; EXE 额外记录本机真实路径 syncFolder。
SYNC_CFG_FILE = os.path.join(DATA_DIR,'sync-config.json')
CACHE_FILE_NAME = '夏种财务缓存.json'
CLOUD_DEFS = [
    ('baidu','百度网盘',['BaiduSyncdisk','百度网盘同步空间',os.path.join('BaiduNetdisk','同步空间'),
                          os.path.join('百度网盘','同步空间'),'BaiduYunSync',os.path.join('BaiduNetdisk','BaiduSyncdisk')]),
    ('weiyun','微云',['微云同步文件夹','WeiyunSync',os.path.join('微云','同步文件夹')]),
    ('quark','夸克网盘',['夸克网盘','QuarkSync','夸克同步文件夹',os.path.join('夸克网盘','同步文件夹')]),
    ('aliyun','阿里云盘',['阿里云盘','AliyunDrive','阿里云盘同步文件夹',os.path.join('阿里云盘','同步文件夹')]),
]
CLOUD_IDS = {c[0]:c[1] for c in CLOUD_DEFS}

def _dir_writable(d):
    try:
        t=os.path.join(d,'.xzc_wtest'); open(t,'w').write('1'); os.remove(t); return True
    except Exception:
        return False

def _scan_roots():
    roots=[]
    home=os.path.expanduser('~')
    for r in (home, os.path.join(home,'Documents'), os.path.join(home,'文档'),
              os.path.join(home,'Desktop'), os.path.join(home,'桌面')):
        roots.append(r)
    extra=os.environ.get('XZC_SYNC_SCAN_ROOTS','')
    for r in extra.split(os.pathsep):
        if r.strip(): roots.append(r.strip())
    if os.name=='nt':
        for ch in 'CDEFGHIJKLMNOPQRSTUVWXYZ':
            d=ch+':\\'
            if os.path.isdir(d): roots.append(d)
    seen=[]; 
    for r in roots:
        if r and r not in seen: seen.append(r)
    return seen

def detect_sync_folders():
    """探测本机网盘同步文件夹: 返回 [{cloudId,cloudName,path,writable}]"""
    found=[]; seen=set()
    for root in _scan_roots():
        for cid,cname,names in CLOUD_DEFS:
            for nm in names:
                p=os.path.join(root,nm)
                key=os.path.normcase(os.path.abspath(p))
                if key in seen: continue
                seen.add(key)
                if os.path.isdir(p):
                    found.append({'cloudId':cid,'cloudName':cname,'path':p,'writable':_dir_writable(p)})
    return found

def default_sync_cfg():
    return {'syncMode':'','cloudId':'','cloudName':'','syncConfirmed':False,
            'syncFolder':'','syncFolderNote':'','cacheFile':CACHE_FILE_NAME,
            'lastWriteAt':0,'lastWriteErr':''}

def load_sync_cfg():
    cfg=default_sync_cfg()
    try:
        with open(SYNC_CFG_FILE,encoding='utf-8') as f:
            d=json.load(f)
        if isinstance(d,dict): cfg.update({k:d[k] for k in cfg if k in d})
    except Exception:
        pass
    return cfg

SYNC_CFG = load_sync_cfg()
_sync_lock = threading.Lock()
_sync_timer = None

def save_sync_cfg():
    try:
        tmp=SYNC_CFG_FILE+'.tmp'
        with open(tmp,'w',encoding='utf-8') as f: json.dump(SYNC_CFG,f,ensure_ascii=False)
        os.replace(tmp,SYNC_CFG_FILE)
    except Exception:
        pass

def sync_enabled():
    return SYNC_CFG.get('syncMode')=='sync' and bool(SYNC_CFG.get('syncFolder'))

def cache_snapshot_text():
    # 与 HTML 版 filePayload 同格式: {app,version,savedAt,theme?,db}
    payload={'app':'夏种财务',
             'version':'v0.5.8 EXE版 网盘同步文件夹自动探测: 管理员版设置页自动探测百度网盘/微云/夸克/阿里云盘同步文件夹, 选定后每次保存自动写入本缓存文件, 网盘客户端自动同步上传。',
             'savedAt':time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime()),
             'db':DB}
    if isinstance(DB.get('theme'),dict): payload['theme']=DB['theme']
    return json.dumps(payload,ensure_ascii=False,indent=1)

def write_cache_snapshot():
    """把整库快照写入同步文件夹的缓存文件; 返回 (ok, err)"""
    if not sync_enabled(): return (False,'未开启网盘同步')
    folder=SYNC_CFG['syncFolder']
    try:
        if not os.path.isdir(folder):
            SYNC_CFG['lastWriteErr']='同步文件夹不存在: '+folder; save_sync_cfg()
            return (False,SYNC_CFG['lastWriteErr'])
        target=os.path.join(folder,SYNC_CFG.get('cacheFile') or CACHE_FILE_NAME)
        tmp=target+'.tmp'
        with _sync_lock:
            with open(tmp,'w',encoding='utf-8') as f: f.write(cache_snapshot_text())
            os.replace(tmp,target)
        SYNC_CFG['lastWriteAt']=int(time.time()*1000); SYNC_CFG['lastWriteErr']=''
        save_sync_cfg()
        return (True,'')
    except Exception as e:
        SYNC_CFG['lastWriteErr']='写入缓存文件失败: '+str(e); save_sync_cfg()
        return (False,SYNC_CFG['lastWriteErr'])

def schedule_cache_write():
    # 数据保存后防抖 0.8 秒再写缓存, 避免聊天等高频保存反复写文件
    global _sync_timer
    if not sync_enabled(): return
    with _sync_lock:
        if _sync_timer: _sync_timer.cancel()
        _sync_timer=threading.Timer(0.8,write_cache_snapshot); _sync_timer.daemon=True
        _sync_timer.start()

def sync_public_cfg():
    c=dict(SYNC_CFG)
    c['enabled']=sync_enabled()
    c['folderExists']=bool(c.get('syncFolder')) and os.path.isdir(c['syncFolder'])
    return c

DB = load_db()

def auth(handler):
    tok=handler.headers.get('X-Token','')
    s=sessions.get(tok)
    if not s or s['exp']<time.time(): return None
    return s['username']

def find_user(name):
    for u in DB['users']:
        if u['username'].lower()==str(name).lower(): return u
    return None

class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def send_json(self,obj,code=200):
        b=json.dumps(obj,ensure_ascii=False).encode('utf-8')
        self.send_response(code); self.send_header('Content-Type','application/json; charset=utf-8')
        self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def read_body(self):
        n=int(self.headers.get('Content-Length','0') or 0)
        return self.rfile.read(n) if n else b''
    def do_GET(self):
        u=urlparse(self.path); p=u.path
        if p=='/' or p=='/index.html':
            if os.path.exists(UI_FILE):
                b=open(UI_FILE,'rb').read()
                self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8')
                self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
            else: self.send_json({'ok':False,'err':'ui missing'},500)
            return
        if p=='/api/health': return self.send_json({'ok':True,'app':'夏种财务管理员版服务器','version':APP_VERSION,'rev':DB.get('rev',0)})
        me=auth(self)
        if not me: return self.send_json({'ok':False,'err':'未登录'},401)
        if p=='/api/db':
            with lock: return self.send_json({'ok':True,'rev':DB.get('rev',0),'db':DB})
        if p=='/api/chat':
            q=parse_qs(u.query); since=int(q.get('since',['0'])[0])
            msgs=[m for m in DB.get('chat',[]) if m['id']>since and (m['to']==me or m['from']==me or m['to']=='all')]
            return self.send_json({'ok':True,'msgs':msgs,'users':[{'username':x['username'],'name':x['name'],'role':x['role'],'enabled':x['enabled']} for x in DB['users']]})
        if p=='/api/files':
            return self.send_json({'ok':True,'files':DB.get('files',[])})
        if p=='/api/sync/status':
            return self.send_json({'ok':True,'config':sync_public_cfg(),'candidates':detect_sync_folders()})
        if p=='/api/files/download':
            q=parse_qs(u.query); fid=q.get('id',[''])[0]
            meta=next((f for f in DB.get('files',[]) if f['id']==fid),None)
            if not meta: return self.send_json({'ok':False,'err':'文件不存在'},404)
            fp=os.path.join(DATA_DIR,'files',fid)
            if not os.path.exists(fp): return self.send_json({'ok':False,'err':'文件丢失'},404)
            b=open(fp,'rb').read()
            self.send_response(200); self.send_header('Content-Type','application/octet-stream')
            self.send_header('Content-Disposition',"attachment; filename*=UTF-8''"+quote(meta['name']))
            self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        return self.send_json({'ok':False,'err':'not found'},404)
    def do_POST(self):
        u=urlparse(self.path); p=u.path
        if p=='/api/login':
            try: body=json.loads(self.read_body() or b'{}')
            except Exception: body={}
            user=find_user(body.get('username',''))
            if not user: return self.send_json({'ok':False,'err':'账号不存在'})
            if user['pass']!=hash_pw(str(body.get('password',''))): return self.send_json({'ok':False,'err':'密码不正确'})
            if not user['enabled']: return self.send_json({'ok':False,'err':'账号已停用'})
            tok=secrets.token_hex(24); sessions[tok]={'username':user['username'],'exp':time.time()+86400*7}
            return self.send_json({'ok':True,'token':tok,'user':{'username':user['username'],'name':user['name'],'role':user['role'],'mustChange':user['mustChange'],'perms':user['perms']}})
        me=auth(self)
        if not me: return self.send_json({'ok':False,'err':'未登录'},401)
        if p=='/api/db':
            try: body=json.loads(self.read_body() or b'{}')
            except Exception: return self.send_json({'ok':False,'err':'数据格式错误'})
            with lock:
                if body.get('rev',0)!=DB.get('rev',0):
                    return self.send_json({'ok':False,'err':'数据已被他人更新','rev':DB.get('rev',0)})
                ndb=body.get('db') or {}
                # 保留服务器侧聊天与文件索引（客户端不覆盖）
                ndb['chat']=DB.get('chat',[]); ndb['files']=DB.get('files',[])
                ndb['rev']=DB.get('rev',0)+1
                DB.clear(); DB.update(ndb); save_db(DB)
                return self.send_json({'ok':True,'rev':DB['rev']})
        if p=='/api/chat':
            try: body=json.loads(self.read_body() or b'{}')
            except Exception: body={}
            text=str(body.get('text','')).strip()
            if not text: return self.send_json({'ok':False,'err':'消息为空'})
            with lock:
                mid=max([m['id'] for m in DB.get('chat',[])],default=0)+1
                msg={'id':mid,'from':me,'to':body.get('to','all'),'text':text[:2000],'ts':int(time.time()*1000)}
                DB.setdefault('chat',[]).append(msg); save_db(DB)
            return self.send_json({'ok':True,'msg':msg})
        if p=='/api/files/upload':
            q=parse_qs(u.query); name=unquote(q.get('name',['file'])[0])[:120]
            data=self.read_body()
            if not data: return self.send_json({'ok':False,'err':'文件为空'})
            if len(data)>50*1024*1024: return self.send_json({'ok':False,'err':'文件超过50MB'})
            fid='f'+secrets.token_hex(8)
            with open(os.path.join(DATA_DIR,'files',fid),'wb') as f: f.write(data)
            with lock:
                meta={'id':fid,'name':name,'size':len(data),'from':me,'ts':int(time.time()*1000)}
                DB.setdefault('files',[]).insert(0,meta); save_db(DB)
            return self.send_json({'ok':True,'file':meta})
        if p=='/api/sync/config':
            u0=find_user(me)
            if not u0 or u0.get('role')!='admin': return self.send_json({'ok':False,'err':'仅管理员可设置缓存同步'})
            try: body=json.loads(self.read_body() or b'{}')
            except Exception: return self.send_json({'ok':False,'err':'数据格式错误'})
            mode=str(body.get('syncMode',''))
            if mode=='local':
                SYNC_CFG.update({'syncMode':'local','cloudId':'','cloudName':'','syncConfirmed':False,
                                 'syncFolder':'','syncFolderNote':str(body.get('syncFolderNote',''))[:200]})
                save_sync_cfg()
                return self.send_json({'ok':True,'config':sync_public_cfg()})
            if mode!='sync': return self.send_json({'ok':False,'err':'syncMode 不正确'})
            folder=str(body.get('syncFolder','')).strip()
            cid=str(body.get('cloudId','other'))
            if cid not in CLOUD_IDS and cid!='other': cid='other'
            if not folder: return self.send_json({'ok':False,'err':'未指定同步文件夹'})
            if not os.path.isdir(folder): return self.send_json({'ok':False,'err':'同步文件夹不存在: '+folder})
            if not _dir_writable(folder): return self.send_json({'ok':False,'err':'同步文件夹不可写（可能被占用或无权限）: '+folder})
            SYNC_CFG.update({'syncMode':'sync','cloudId':cid,
                             'cloudName':CLOUD_IDS.get(cid,'其他网盘'),
                             'syncConfirmed':True,'syncFolder':folder,
                             'syncFolderNote':str(body.get('syncFolderNote',''))[:200],
                             'cacheFile':CACHE_FILE_NAME})
            save_sync_cfg()
            ok,err=write_cache_snapshot()
            return self.send_json({'ok':ok,'err':err,'config':sync_public_cfg()})
        if p=='/api/sync/write-now':
            u0=find_user(me)
            if not u0 or u0.get('role')!='admin': return self.send_json({'ok':False,'err':'仅管理员可操作'})
            ok,err=write_cache_snapshot()
            return self.send_json({'ok':ok,'err':err,'config':sync_public_cfg()})
        if p=='/api/logout':
            sessions.pop(self.headers.get('X-Token',''),None); return self.send_json({'ok':True})
        return self.send_json({'ok':False,'err':'not found'},404)

if __name__=='__main__':
    print('夏种财务管理员版服务器启动: http://0.0.0.0:%d  数据目录: %s' % (PORT, DATA_DIR))
    ThreadingHTTPServer(('0.0.0.0',PORT),H).serve_forever()
