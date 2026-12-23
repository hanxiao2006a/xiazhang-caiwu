# 夏种财务 员工版：连接管理员版服务器（本地代理界面，数据全在管理员电脑）
import os, sys, json, threading, webbrowser, time, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
BASE=os.path.dirname(os.path.abspath(sys.executable if getattr(sys,'frozen',False) else __file__))
CFG=os.path.join(BASE,'employee-config.json')
try:
    _t=os.path.join(BASE,'.wtest'); open(_t,'w').write('1'); os.remove(_t)
except Exception:
    _ad=os.path.join(os.environ.get('APPDATA') or os.path.expanduser('~'),'XiazhangCaiwu'); os.makedirs(_ad,exist_ok=True); CFG=os.path.join(_ad,'employee-config.json')
_uip=os.path.join(getattr(sys,'_MEIPASS',BASE),'ui.html')
UI=open(_uip,'rb').read() if os.path.exists(_uip) else b''
def load_cfg():
    try: return json.load(open(CFG,encoding='utf-8'))
    except Exception: return {}
cfg=load_cfg()
SERVER=cfg.get('server','')
class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def do_GET(self): self.handle_req('GET')
    def do_POST(self): self.handle_req('POST')
    def handle_req(self,method):
        if self.path in ('/','/index.html'):
            self.send_response(200); self.send_header('Content-Type','text/html; charset=utf-8')
            self.send_header('Content-Length',str(len(UI))); self.end_headers(); self.wfile.write(UI); return
        if self.path=='/api/serverinfo':
            b=json.dumps({'server':SERVER}).encode()
            self.send_response(200); self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b); return
        # 代理到管理员服务器
        length=int(self.headers.get('Content-Length','0') or 0)
        body=self.rfile.read(length) if length else None
        req=urllib.request.Request(SERVER+self.path,data=body,method=method)
        for k in ('Content-Type','X-Token'):
            if self.headers.get(k): req.add_header(k,self.headers[k])
        try:
            with urllib.request.urlopen(req,timeout=30) as r:
                data=r.read(); code=r.status; ct=r.headers.get('Content-Type','application/json')
        except urllib.error.HTTPError as e:
            data=e.read(); code=e.code; ct=e.headers.get('Content-Type','application/json')
        except Exception as e:
            data=json.dumps({'ok':False,'err':'无法连接管理员服务器，请确认管理员版已启动且地址正确'}).encode(); code=502; ct='application/json'
        self.send_response(code); self.send_header('Content-Type',ct)
        self.send_header('Content-Length',str(len(data))); self.end_headers(); self.wfile.write(data)
if __name__=='__main__':
    if not SERVER:
        print('首次使用：请输入管理员电脑的连接地址，例如 http://192.168.1.10:8765')
        SERVER=input('管理员服务器地址: ').strip()
        if SERVER and not SERVER.startswith('http'): SERVER='http://'+SERVER
        json.dump({'server':SERVER},open(CFG,'w',encoding='utf-8'))
    print('夏种财务员工版 v0.6.2 已启动，连接管理员服务器：'+SERVER)
    threading.Thread(target=lambda:(time.sleep(1.0),webbrowser.open('http://127.0.0.1:8766/')),daemon=True).start()
    ThreadingHTTPServer(('127.0.0.1',8766),H).serve_forever()
