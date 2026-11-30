import json, os, socket, subprocess, sys, time
from pathlib import Path
from threading import Thread

import httpx
import uvicorn
from websockets.sync.client import connect
from interfaces.web.app import create_app
from infrastructure.persistence.session_index import SessionIndex

sys.path.insert(0, str(Path('tools/diagnostics').resolve()))
from verify_web_review import until

data = Path('var/wb-replay').resolve()
session = max(data.glob('replay-*'), key=lambda p: p.stat().st_ctime)
edge = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')
profile = data / ('_edge_test_' + str(time.time_ns()))
with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0))
    base = f'http://127.0.0.1:{sock.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(create_app(SessionIndex(data)), log_level='error'))
    worker = Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    worker.start()
    with httpx.Client(trust_env=False) as http:
        until(lambda: http.get(base + '/openapi.json').is_success)
        with subprocess.Popen([str(edge), '--headless=new', '--disable-gpu', '--no-first-run',
                               '--no-proxy-server', '--disable-background-networking',
                               '--window-size=1024,900', '--remote-debugging-port=0',
                               f'--user-data-dir={profile}', base + '/'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as browser:
            try:
                port = until(lambda: (profile / 'DevToolsActivePort').read_text()).splitlines()[0]
                pages = http.get(f'http://127.0.0.1:{port}/json/list').json()
                page = next((page for page in pages if page['url'].startswith(base)), pages[0])
                with connect(page['webSocketDebuggerUrl'], open_timeout=8) as ws:
                    count = 0
                    errors = []
                    def send(method, params=None):
                        global count
                        count += 1
                        ws.send(json.dumps({'id': count, 'method': method, 'params': params or {}}))
                        while True:
                            msg = json.loads(ws.recv(timeout=10))
                            if msg.get('method') == 'Runtime.exceptionThrown':
                                errors.append(msg['params'])
                            if msg.get('id') == count:
                                assert 'error' not in msg, msg
                                return msg.get('result', {})
                    def js(expr):
                        response = send('Runtime.evaluate', {'expression': expr, 'returnByValue': True})
                        assert 'exceptionDetails' not in response, response
                        return response['result'].get('value')
                    send('Runtime.enable')
                    send('Page.enable')
                    if not js('location.href').startswith(base):
                        send('Page.navigate', {'url':base+'/'})
                    until(lambda: js("!!document.querySelector('#session-list li .del')"))
                    js("[...document.querySelectorAll('#session-list li')].find(x=>x.firstChild.textContent===" + json.dumps(session.name) + ").click()")
                    until(lambda: js("document.querySelector('#workbench-body').textContent.includes('已生效')"))
                    assert js("Array.from(document.querySelectorAll('#views canvas:not([hidden])')).length") == 4
                    js("document.querySelector('[data-stage=fragments]').click()")
                    until(lambda: js("!!document.querySelector('.workbench-lanes')"))
                    assert len(js("[...document.querySelectorAll('.workbench-interval.episode')].map(x=>x.textContent)")) == 2
                    def press(text):
                        assert js("(()=>{const x=[...document.querySelectorAll('#workbench-body button')].find(b=>b.textContent===" + json.dumps(text) + "); if(!x||x.disabled)return false; x.click();return true})()")
                    press('划分指令')
                    js("(()=>{const x=[...document.querySelectorAll('#workbench-body label')].find(x=>x.firstChild.textContent.trim()==='Subtask').querySelector('select');x.value='position_needle';x.dispatchEvent(new Event('change'));})()")
                    press('添加 Subtask')
                    rect = js("""(()=>{const row=[...document.querySelectorAll('.workbench-lane')].find(x=>x.firstChild.textContent==='Subtask'); const lane=row.lastChild; lane.style.transform='scaleX(.8)'; lane.style.transformOrigin='left'; lane.scrollIntoView({block:'center'}); const r=lane.getBoundingClientRect();return [r.left,r.top,r.width,r.height];})()""")
                    x, y, width, height = rect
                    y += height / 2
                    def mouse(kind, fraction, pressed):
                        send('Input.dispatchMouseEvent', {'type':kind,'x':x+width*fraction,'y':y,'button':'left','buttons':pressed,'clickCount':1})
                    mouse('mousePressed', .02, 1)
                    mouse('mouseMoved', .06, 1)
                    mouse('mouseReleased', .06, 0)
                    until(lambda: js("document.querySelectorAll('.workbench-interval.segment').length===2"))
                    assert js("document.querySelector('#workbench-dirty').textContent") == '有未保存修改'
                    assert js("document.querySelector('[data-stage=quality]').disabled")
                    js("window.confirm=()=>{window.leavePrompts=(window.leavePrompts||0)+1;return false}")
                    js("[...document.querySelectorAll('#session-list li')].find(x=>x.dataset.session && x.dataset.session!==" + json.dumps(session.name) + ").click()")
                    assert js("window.leavePrompts") == 1
                    assert js("document.querySelector('#session-name').textContent") == session.name
                    press('撤销')
                    assert js("document.querySelectorAll('.workbench-interval.segment').length") == 1
                    press('重做')
                    assert js("document.querySelectorAll('.workbench-interval.segment').length") == 2
                    press('撤销')
                    js("document.querySelector('[data-stage=quality]').click()")
                    until(lambda: js("document.querySelector('#workbench-body').textContent.includes('运行系统检查')"))
                    assert js("document.querySelector('#workbench-body').textContent.includes('需要重新验收')")
                    send('Emulation.setDeviceMetricsOverride', {'width':720,'height':880,'deviceScaleFactor':1,'mobile':False})
                    assert js("document.querySelector('#dataset-workbench').getBoundingClientRect().right <= window.innerWidth")
                    assert not errors, errors
                    print('Edge passed: four streams, four stages, scaled drag, draft isolation, undo/redo, stale quality, narrow viewport')
            finally:
                browser.terminate()
    server.should_exit = True
    worker.join(timeout=10)
