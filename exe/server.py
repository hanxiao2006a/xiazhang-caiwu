# 夏种财务 管理员版服务器 (Python 标准库 + qrcode 二维码生成, 无其他第三方依赖)
import json, os, sys, time, hashlib, secrets, threading, mimetypes, base64, socket, io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote, quote

APP_VERSION = 'v0.6.2'
# v0.6.1 权限开关20项（键名与 HTML 基底一致：voucherDel/budgetApprove；
# 旧 EXE 的 voucherDelete/budgetApproval 自动迁移）；管理员全开；
# 旧员工无对应键默认全开不锁人（员工管理除外，防提权）；permsetV2=旧版已按20项保存，缺失键按关闭。
PERM_KEYS = ['voucherAdd','voucherDel','audit','close','export','books','subject','invoice',
             'tax','report','assets','cashier','stock','payroll','budgetApprove','import',
             'backup','users','chat','settings']
PERM_ALIASES = {'voucherDelete': 'voucherDel', 'budgetApproval': 'budgetApprove'}
USER_LIMIT = 200  # 员工上限（非管理员人数，管理员不计入，与前端 EMP_LIMIT 一致）
def all_perms(with_users):
    return {k: bool(with_users or k != 'users') for k in PERM_KEYS}
def normalize_user_perms(user):
    perms = user.get('perms')
    if not isinstance(perms, dict): return user
    for old, new in PERM_ALIASES.items():
        if new not in perms and old in perms: perms[new] = perms[old]
        perms.pop(old, None)
    if perms.get('permsetV2'):
        for k in PERM_KEYS:
            if k not in perms: perms[k] = False
        perms.pop('permsetV2', None)
    return user
def can_perm(user, key):
    if not user: return False
    if user.get('role') == 'admin': return True
    perms = user.get('perms') or {}
    key = PERM_ALIASES.get(key, key)
    if key in perms: return bool(perms.get(key))
    for old, new in PERM_ALIASES.items():
        if new == key and old in perms: return bool(perms.get(old))
    if perms.get('permsetV2'): return False
    return key != 'users'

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
        u("hecunzhen","管理员","nanbate1","admin",all_perms(True)),
        u("zhangsan","张三","123456","staff",all_perms(False)),
        u("lisi","李四","123456","staff",all_perms(False))],
        "books":[],"logs":[],"chat":[],"files":[]}

def load_db():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE,encoding='utf-8') as f: db = json.load(f)
            for u in db.get('users', []): normalize_user_perms(u)
            return db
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
             'version':'v0.6.2 EXE版导航翻页按钮移底部（▲上一页/▼下一页并排底部，三端一致）。\nv0.6.1 EXE版界面整体同步HTML v0.6.4（2026-12-23）：26导航补齐往来账龄/库存/工资/数据接口与12模块；导航栏翻页（▲上一页/▼下一页按一屏滚动、当前项自动定位）；权限20项键名同步基底（voucherDel/budgetApprove，旧键自动迁移）真生效；员工上限200人（管理员不计入）；设置员工登录二维码+链接（一次性5分钟）；服务器模式（数据在管理员电脑，扫码登录/局域网入口/聊天文件/网盘同步保留，本地缓存设置与专业版服务器同步等不适用入口隐藏）。\nv0.6.0 EXE版：权限20项、员工上限200、设置员工二维码。v0.5.9 二维码扫描登录+局域网入口。v0.5.8 网盘同步文件夹自动探测。',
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

# ---------- 局域网入口 + 二维码扫描登录 (v0.5.9) ----------
qr_tokens = {}  # token -> {username, exp, used}
QR_TTL = int(os.environ.get('XZC_QR_TTL','300'))  # 一次性登录令牌有效期 5 分钟

def get_lan_ips():
    """探测本机局域网 IPv4 地址列表 (去重, 私有网段优先)"""
    ips=[]
    # UDP connect 技巧: 取默认出口网卡地址 (不真正发包)
    try:
        s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); s.settimeout(0.5)
        s.connect(('8.8.8.8',80)); ip=s.getsockname()[0]; s.close()
        if ip and not ip.startswith('127.'): ips.append(ip)
    except Exception: pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(),None,socket.AF_INET):
            ip=info[4][0]
            if ip and not ip.startswith('127.') and ip not in ips: ips.append(ip)
    except Exception: pass
    def prio(ip):
        if ip.startswith('192.168.'): return 0
        if ip.startswith('10.'): return 1
        if ip.startswith('172.'): return 2
        return 3
    ips.sort(key=prio)
    return ips

def lan_urls():
    return ['http://%s:%d' % (ip,PORT) for ip in get_lan_ips()]

def make_qr_svg(text):
    """生成二维码 SVG 字符串; qrcode 库缺失时返回空串"""
    try:
        import qrcode
        import qrcode.image.svg
        img=qrcode.make(text,image_factory=qrcode.image.svg.SvgPathImage,border=2)
        buf=io.BytesIO(); img.save(buf)
        return buf.getvalue().decode('utf-8')
    except Exception:
        return ''

def server_log(username,name,action,detail):
    DB.setdefault('logs',[]).append({'t':time.strftime('%Y-%m-%dT%H:%M:%S.000Z',time.gmtime()),
        'user':username,'name':name,'book':'-','action':action,'detail':detail})
    if len(DB['logs'])>3000: DB['logs']=DB['logs'][-3000]
    save_db(DB)

def cleanup_qr_tokens():
    now=time.time()
    for t in [t for t,v in qr_tokens.items() if v['exp']<now or v.get('used')]:
        qr_tokens.pop(t,None)

# ---------- 管理员扫码登录 (v0.5.9 追加) ----------
# 网页登录页请求扫码会话 -> 显示二维码 -> 管理员手机扫码打开确认页
# -> 输管理员密码(或已登录管理员一键)确认 -> 网页端轮询到授权自动登录
scan_sessions = {}  # code -> {exp, status: pending/authorized, username, session_token}
SCAN_TTL = int(os.environ.get('XZC_SCAN_TTL','120'))  # 扫码码 2 分钟有效

def cleanup_scan_sessions():
    now=time.time()
    for c in [c for c,v in scan_sessions.items() if v['exp']<now]:
        scan_sessions.pop(c,None)

def request_base(handler):
    """二维码里的地址: 优先用请求 Host(非回环时), 否则用本机局域网 IP"""
    host=(handler.headers.get('Host','') or '').strip()
    hostname=host.split(':')[0].lower()
    if hostname and hostname not in ('127.0.0.1','localhost','::1'):
        return 'http://'+host
    urls=lan_urls()
    return urls[0] if urls else ('http://'+host if host else 'http://127.0.0.1:%d'%PORT)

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
        if p=='/api/qr/login':
            q=parse_qs(u.query); tok=q.get('token',[''])[0]
            with lock:
                cleanup_qr_tokens()
                rec=qr_tokens.get(tok)
                if not rec: return self.send_json({'ok':False,'err':'二维码已失效或不存在，请联系管理员重新生成'})
                if rec.get('used'): return self.send_json({'ok':False,'err':'该二维码已被使用，请联系管理员重新生成'})
                if rec['exp']<time.time():
                    qr_tokens.pop(tok,None)
                    return self.send_json({'ok':False,'err':'二维码已过期（5分钟有效），请联系管理员重新生成'})
                user=find_user(rec['username'])
                if not user or not user['enabled']:
                    qr_tokens.pop(tok,None)
                    return self.send_json({'ok':False,'err':'账号已停用，无法扫码登录'})
                rec['used']=True; qr_tokens.pop(tok,None)
                stok=secrets.token_hex(24); sessions[stok]={'username':user['username'],'exp':time.time()+86400*7}
                server_log(user['username'],user['name'],'扫码登录','二维码扫描登录成功')
            return self.send_json({'ok':True,'token':stok,'user':{'username':user['username'],'name':user['name'],'role':user['role'],'mustChange':user['mustChange'],'perms':user['perms']}})
        if p=='/api/scan/status':
            q=parse_qs(u.query); code=q.get('code',[''])[0]
            with lock:
                cleanup_scan_sessions()
                rec=scan_sessions.get(code)
                if not rec: return self.send_json({'ok':False,'status':'expired','err':'扫码码已过期或不存在，请刷新二维码'})
                if rec['status']!='authorized':
                    return self.send_json({'ok':True,'status':'pending'})
                stok=rec['session_token']; uname=rec['username']
                scan_sessions.pop(code,None)  # 单次领取, 领取后作废
                user=find_user(uname)
            return self.send_json({'ok':True,'status':'authorized','token':stok,
                'user':{'username':user['username'],'name':user['name'],'role':user['role'],'mustChange':user['mustChange'],'perms':user['perms']}})
        me=auth(self)
        if not me: return self.send_json({'ok':False,'err':'未登录'},401)
        if p=='/api/whoami':
            u0=find_user(me)
            if not u0: return self.send_json({'ok':False,'err':'未登录'},401)
            return self.send_json({'ok':True,'user':{'username':u0['username'],'name':u0['name'],'role':u0['role'],'enabled':u0['enabled']}})
        if p=='/api/db':
            with lock: return self.send_json({'ok':True,'rev':DB.get('rev',0),'db':DB})
        if p=='/api/chat':
            if not can_perm(find_user(me),'chat'): return self.send_json({'ok':False,'err':'权限不足：你没有「聊天文件」权限，请联系管理员开通'},403)
            q=parse_qs(u.query); since=int(q.get('since',['0'])[0])
            msgs=[m for m in DB.get('chat',[]) if m['id']>since and (m['to']==me or m['from']==me or m['to']=='all')]
            return self.send_json({'ok':True,'msgs':msgs,'users':[{'username':x['username'],'name':x['name'],'role':x['role'],'enabled':x['enabled']} for x in DB['users']]})
        if p=='/api/files':
            if not can_perm(find_user(me),'chat'): return self.send_json({'ok':False,'err':'权限不足：你没有「聊天文件」权限，请联系管理员开通'},403)
            return self.send_json({'ok':True,'files':DB.get('files',[])})
        if p=='/api/sync/status':
            return self.send_json({'ok':True,'config':sync_public_cfg(),'candidates':detect_sync_folders()})
        if p=='/api/lan':
            urls=lan_urls()
            return self.send_json({'ok':True,'ips':get_lan_ips(),'urls':urls,'port':PORT,
                'qrSvg':make_qr_svg(urls[0]) if urls else ''})
        if p=='/api/qr/image':
            q=parse_qs(u.query); text=q.get('text',[''])[0][:500]
            svg=make_qr_svg(text)
            if not svg: return self.send_json({'ok':False,'err':'二维码生成失败（缺少 qrcode 库）'},500)
            b=svg.encode('utf-8')
            self.send_response(200); self.send_header('Content-Type','image/svg+xml; charset=utf-8')
            self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        if p=='/api/files/download':
            if not can_perm(find_user(me),'chat'): return self.send_json({'ok':False,'err':'权限不足：你没有「聊天文件」权限，请联系管理员开通'},403)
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
        if p=='/api/scan/new':
            with lock:
                cleanup_scan_sessions()
                code=secrets.token_urlsafe(16)
                scan_sessions[code]={'exp':time.time()+SCAN_TTL,'status':'pending','username':'','session_token':''}
                url=request_base(self)+'/?scanconfirm='+code
            return self.send_json({'ok':True,'code':code,'url':url,'qrSvg':make_qr_svg(url),'expiresIn':SCAN_TTL})
        if p=='/api/scan/confirm':
            try: body=json.loads(self.read_body() or b'{}')
            except Exception: body={}
            code=str(body.get('code',''))
            with lock:
                cleanup_scan_sessions()
                rec=scan_sessions.get(code)
                if not rec: return self.send_json({'ok':False,'err':'扫码码已过期或不存在，请在电脑端刷新二维码'})
                if rec['status']=='authorized': return self.send_json({'ok':False,'err':'该扫码码已被确认，不能重复使用'})
                admin=None
                me0=auth(self)
                if me0:
                    u0=find_user(me0)
                    if u0 and u0.get('role')=='admin' and u0['enabled']: admin=u0
                if not admin:
                    pw=str(body.get('password',''))
                    uname=str(body.get('username','')).strip()
                    cands=[u for u in DB['users'] if u.get('role')=='admin' and u['enabled']
                           and (not uname or u['username'].lower()==uname.lower())]
                    for u in cands:
                        if u['pass']==hash_pw(pw): admin=u; break
                if not admin:
                    server_log(str(body.get('username','')) or '-','-','扫码确认失败','管理员密码不正确或非管理员账号')
                    return self.send_json({'ok':False,'err':'管理员密码不正确'})
                stok=secrets.token_hex(24); sessions[stok]={'username':admin['username'],'exp':time.time()+86400*7}
                rec['status']='authorized'; rec['username']=admin['username']; rec['session_token']=stok
                server_log(admin['username'],admin['name'],'扫码确认登录','管理员手机扫码确认，电脑端自动登录')
            return self.send_json({'ok':True,'msg':'已确认，电脑端将自动登录'})
        me=auth(self)
        if not me: return self.send_json({'ok':False,'err':'未登录'},401)
        if p=='/api/db':
            try: body=json.loads(self.read_body() or b'{}')
            except Exception: return self.send_json({'ok':False,'err':'数据格式错误'})
            with lock:
                if body.get('rev',0)!=DB.get('rev',0):
                    return self.send_json({'ok':False,'err':'数据已被他人更新','rev':DB.get('rev',0)})
                ndb=body.get('db') or {}
                nusers=ndb.get('users') or []
                for _u in nusers: normalize_user_perms(_u)
                if sum(1 for _u in nusers if _u.get('role')!='admin')>USER_LIMIT:
                    return self.send_json({'ok':False,'err':'员工已达上限 %d 人，不能再新增'%USER_LIMIT,'rev':DB.get('rev',0)})
                me_user=find_user(me)
                if not can_perm(me_user,'users'):
                    # 无员工管理权限：只允许改自己的密码字段（改密流程），其余账号/权限/角色不得变更
                    def strip_self(users):
                        out=[]
                        for x in users:
                            y=dict(x)
                            if str(y.get('username','')).lower()==me.lower():
                                for k in ('pass','passPlain','mustChange'): y.pop(k,None)
                            out.append(y)
                        return out
                    if json.dumps(strip_self(nusers),sort_keys=True,ensure_ascii=False)!=json.dumps(strip_self(DB.get('users',[])),sort_keys=True,ensure_ascii=False):
                        return self.send_json({'ok':False,'err':'权限不足：你没有「员工管理」权限，不能修改账号与权限','rev':DB.get('rev',0)})
                elif me_user and me_user.get('role')!='admin':
                    # 有员工管理权限的员工：不得新增/修改管理员账号，不得改自己的角色与权限
                    old_admins={str(x.get('username','')).lower():x for x in DB.get('users',[]) if x.get('role')=='admin'}
                    for x in nusers:
                        un=str(x.get('username','')).lower()
                        if x.get('role')=='admin' and old_admins.get(un)!=x:
                            return self.send_json({'ok':False,'err':'员工管理权限不能新增或修改管理员账号，请联系管理员','rev':DB.get('rev',0)})
                        if un==me.lower():
                            old_self=find_user(me) or {}
                            if x.get('role')!=old_self.get('role') or x.get('perms')!=old_self.get('perms'):
                                return self.send_json({'ok':False,'err':'不能修改自己的角色与权限，请联系管理员','rev':DB.get('rev',0)})
                    if any(un not in {str(x.get('username','')).lower() for x in nusers} for un in old_admins):
                        return self.send_json({'ok':False,'err':'员工管理权限不能删除管理员账号，请联系管理员','rev':DB.get('rev',0)})
                # 保留服务器侧聊天与文件索引（客户端不覆盖）
                ndb['chat']=DB.get('chat',[]); ndb['files']=DB.get('files',[])
                ndb['rev']=DB.get('rev',0)+1
                DB.clear(); DB.update(ndb); save_db(DB)
                return self.send_json({'ok':True,'rev':DB['rev']})
        if p=='/api/chat':
            if not can_perm(find_user(me),'chat'): return self.send_json({'ok':False,'err':'权限不足：你没有「聊天文件」权限，请联系管理员开通'},403)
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
            if not can_perm(find_user(me),'chat'): return self.send_json({'ok':False,'err':'权限不足：你没有「聊天文件」权限，请联系管理员开通'},403)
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
        if p=='/api/qr/create':
            u0=find_user(me)
            if not u0 or u0.get('role')!='admin': return self.send_json({'ok':False,'err':'仅管理员可生成登录二维码'})
            try: body=json.loads(self.read_body() or b'{}')
            except Exception: body={}
            user=find_user(body.get('username',''))
            if not user: return self.send_json({'ok':False,'err':'账号不存在'})
            if not user['enabled']: return self.send_json({'ok':False,'err':'账号已停用，不能生成登录二维码'})
            with lock:
                cleanup_qr_tokens()
                tok=secrets.token_urlsafe(24)
                qr_tokens[tok]={'username':user['username'],'exp':time.time()+QR_TTL,'used':False}
                urls=lan_urls()
                base=str(body.get('base','')).strip() or (urls[0] if urls else 'http://127.0.0.1:%d'%PORT)
                login_url=base+'/?qr='+tok
                server_log(me,u0['name'],'生成登录二维码','为 '+user['name']+'（'+user['username']+'）生成一次性登录二维码')
            return self.send_json({'ok':True,'url':login_url,'qrSvg':make_qr_svg(login_url),
                'username':user['username'],'name':user['name'],'expiresIn':QR_TTL})
        if p=='/api/logout':
            sessions.pop(self.headers.get('X-Token',''),None); return self.send_json({'ok':True})
        return self.send_json({'ok':False,'err':'not found'},404)

if __name__=='__main__':
    print('夏种财务管理员版服务器启动: http://0.0.0.0:%d  数据目录: %s' % (PORT, DATA_DIR))
    ThreadingHTTPServer(('0.0.0.0',PORT),H).serve_forever()
