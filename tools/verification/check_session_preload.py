import json
import socket
import subprocess
import sys
import time
from pathlib import Path
from threading import Thread
from unittest.mock import patch, PropertyMock

import httpx
import uvicorn
from websockets.sync.client import connect
from interfaces.web.app import create_app
from infrastructure.video.frames import FrameService
from infrastructure.persistence.session_index import SessionIndex

sys.path.insert(0, str(Path('tools/diagnostics').resolve()))
from verify_web_review import until

source = Path('sessions').resolve()
run = Path('var/preload-check') / str(time.time_ns())
run.mkdir(parents=True)
edge = Path('C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe')
names = ['validation_30hz_20261121_1736', 'test_20261122_214726']

with (socket.socket() as sock,
      patch.object(FrameService, 'cache_dir', return_value=(run / 'previews').resolve()),
      patch.object(SessionIndex, 'log_root', new_callable=PropertyMock, return_value=(run / 'logs').resolve())):
    sock.bind(('127.0.0.1', 0))
    base = f'http://127.0.0.1:{sock.getsockname()[1]}'
    server = uvicorn.Server(uvicorn.Config(create_app(SessionIndex(source)), log_level='error'))
    worker = Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
    worker.start()
    try:
        with httpx.Client(trust_env=False) as http:
            until(lambda: http.get(base + '/openapi.json').is_success)
            with subprocess.Popen([str(edge), '--headless=new', '--disable-gpu', '--no-first-run',
                                   '--no-proxy-server', '--disable-background-networking',
                                   '--window-size=1280,900', '--remote-debugging-port=0',
                                   f'--user-data-dir={(run / "edge").resolve()}', base],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                  creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as browser:
                try:
                    port = until(lambda: (run / 'edge' / 'DevToolsActivePort').read_text()).splitlines()[0]
                    pages = http.get(f'http://127.0.0.1:{port}/json/list').json()
                    page = next((page for page in pages if page['url'].startswith(base)), pages[0])
                    with connect(page['webSocketDebuggerUrl'], open_timeout=8) as ws:
                        count = 0
                        exceptions = []
                        def send(method, params=None):
                            global count
                            count += 1
                            ws.send(json.dumps({'id': count, 'method': method, 'params': params or {}}))
                            while True:
                                msg = json.loads(ws.recv(timeout=12))
                                if msg.get('method') == 'Runtime.exceptionThrown':
                                    exceptions.append(msg['params'])
                                if msg.get('id') == count:
                                    assert 'error' not in msg, msg
                                    return msg.get('result', {})
                        def js(expr):
                            result = send('Runtime.evaluate', {'expression':expr, 'returnByValue':True})
                            assert 'exceptionDetails' not in result, result
                            return result['result'].get('value')
                        send('Runtime.enable')
                        if not js('location.href').startswith(base):
                            send('Page.navigate', {'url': base})
                        until(lambda: js("document.querySelectorAll('#session-list li[data-session]').length >= 2"))
                        js("""(() => {
                          const bar = document.querySelector('#preload-bar');
                          window.records = [];
                          const request = window.fetch;
                          window.fetch = (url, options) => {
                            if (String(url).includes('/frames/batch-bin')) {
                              const requestBody = JSON.parse(options.body);
                              const entry = {session: String(url), rows: requestBody.rows, t:performance.now(), abort:false};
                              records.push(entry);
                              options.signal?.addEventListener('abort', () => {entry.abort=true;});
                              if (window.forceSlow && requestBody.rows.length > 1) {
                                return new Promise((_, reject) => options.signal.addEventListener('abort',
                                  () => reject(new DOMException('aborted', 'AbortError')), {once:true}));
                              }
                            }
                            return request(url, options);
                          };
                          new MutationObserver(() => {
                            if (bar.hidden) window.finishedAt = performance.now();
                          }).observe(bar, {attributes:true, attributeFilter:['hidden']});
                        })()""")
                        def select_session(name):
                            js("""(() => { window.records.length = 0; window.finishedAt = null;
                               window.selectedAt = performance.now();
                               document.querySelector('[data-session=' + """ + json.dumps(name) + """ + ']').click();
                            })()""")
                        for name in names:
                            select_session(name)
                            until(lambda: js('window.finishedAt !== null && records.length > 0'))
                            metrics = js("""({ms:Math.round(finishedAt-selectedAt), firstMs:Math.round(records[0].t-selectedAt),
                              cached:CAMERAS.map(cam=>frameCache(cam).size), requests:records.length})""")
                            assert 0 < metrics['ms'] < 5000, metrics
                            assert len(metrics['cached']) == 4 and min(metrics['cached']) == 60, metrics
                            assert js("document.querySelector('#preload-bar').hidden")
                            print(name, metrics)
                        js("window.records.length=0; showRow(400)")
                        until(lambda: js("CAMERAS.every(cam=>frameCache(cam).has(400))"))
                        assert js("records.length===4 && records.every(r=>r.rows.length===1 && r.rows[0]===400)")
                        assert js("document.querySelector('#preload-bar').hidden")
                        js("window.records.length=0; showRow(4); showRow(400)")
                        assert js("records.length===0")
                        js("togglePlay()")
                        until(lambda: js("state.row > 405 && records.some(r=>r.rows.length>1)"))
                        assert js("document.querySelector('#preload-bar').hidden")
                        js("stopPlay()")
                        js("window.forceSlow=true")
                        select_session(names[0])
                        until(lambda: js("window.finishedAt !== null && records.some(r=>r.rows.length===1)"))
                        timeout = js("""({ms:Math.round(finishedAt-selectedAt), aborts:records.filter(r=>r.abort).length,
                           batches:records.filter(r=>r.rows.length>1).length})""")
                        assert 4700 <= timeout['ms'] <= 5000 and timeout['aborts'] == timeout['batches'] == 4, timeout
                        until(lambda: js("CAMERAS.every(cam=>frameCache(cam).has(0))"))
                        assert not exceptions, exceptions
                        print('Slow responses aborted with exact-row fallback:', timeout)
                finally:
                    browser.terminate()
    finally:
        server.should_exit = True
        worker.join(timeout=10)
