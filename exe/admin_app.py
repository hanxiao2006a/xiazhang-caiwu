# 夏种财务 管理员版：启动服务器并打开浏览器
import os, sys, threading, webbrowser, time
os.environ.setdefault('XZC_PORT','8765')
import server
def open_browser():
    time.sleep(1.2); webbrowser.open('http://127.0.0.1:8765/')
if __name__=='__main__':
    threading.Thread(target=open_browser,daemon=True).start()
    print('夏种财务管理员版 v0.6.2 已启动。员工连接地址：本机IP:8765（窗口不要关闭）')
    server.ThreadingHTTPServer(('0.0.0.0',8765),server.H).serve_forever()
