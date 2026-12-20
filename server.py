# 夏种财务 管理员版服务器 (Python 标准库, 无第三方依赖)
import json, os, sys, time, hashlib, secrets, threading, mimetypes, base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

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
        if p=='/api/health': return self.send_json({'ok':True,'app':'夏种财务管理员版服务器','rev':DB.get('rev',0)})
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
        if p=='/api/logout':
            sessions.pop(self.headers.get('X-Token',''),None); return self.send_json({'ok':True})
        return self.send_json({'ok':False,'err':'not found'},404)

if __name__=='__main__':
    print('夏种财务管理员版服务器启动: http://0.0.0.0:%d  数据目录: %s' % (PORT, DATA_DIR))
    ThreadingHTTPServer(('0.0.0.0',PORT),H).serve_forever()
