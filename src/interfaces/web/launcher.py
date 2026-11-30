"""Start the local Web platform and open it once the server is ready."""
from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import threading
import time
import webbrowser
from contextlib import closing
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import uvicorn

from interfaces.web.app import DEFAULT_PORT, WEB_LAUNCHER, create_app
from infrastructure.config.service_logging import UVICORN_LOG_CONFIG, configure_logging

HOST = '127.0.0.1'
PORT_ATTEMPTS = 10
logger = logging.getLogger(__name__)


def _running_here(port: int) -> bool:
    with closing(HTTPConnection(HOST, port, timeout=0.75)) as conn:
        try:
            conn.request('GET', '/api/acquisition/configs')
            response = conn.getresponse()
            if response.status != 200:
                return False
            info = json.loads(response.read(65536))
        except (OSError, HTTPException, ValueError):
            return False
    if not isinstance(info, dict):
        return False
    launcher = info.get('launcher')
    return isinstance(launcher, str) and Path(launcher) == WEB_LAUNCHER


def _open_when_ready(server: uvicorn.Server, url: str) -> None:
    while not server.started:
        if server.should_exit:
            return
        time.sleep(0.1)
    webbrowser.open(url)


def _run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', type=int, default=DEFAULT_PORT,
                        help='preferred local port')
    parser.add_argument('--no-browser', action='store_true',
                        help='do not open a browser tab (used by automatic restarts)')
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error('--port must be between 1 and 65535')

    for port in range(args.port, min(args.port + PORT_ATTEMPTS, 65536)):
        url = f'http://{HOST}:{port}/'
        with socket.socket() as listener:
            if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind((HOST, port))
            except OSError:
                if _running_here(port):
                    print(f'Opening the running Web platform at {url}', flush=True)
                    if not args.no_browser:
                        webbrowser.open(url)
                    return 0
                continue

            config = uvicorn.Config(create_app(), host=HOST, port=port,
                                    log_config=dict(UVICORN_LOG_CONFIG))
            server = uvicorn.Server(config)
            print(f'datacollection Web platform: {url}', flush=True)
            print('Keep this window open. Press Ctrl+C to stop the Web service.', flush=True)
            if not args.no_browser:
                threading.Thread(target=_open_when_ready, args=(server, url), daemon=True).start()
            server.run(sockets=[listener])
            return 0 if server.started else 1

    print(f'No available local port starting at {args.port}. Try --port with another port.',
          flush=True)
    return 1


def main(argv: list[str] | None = None) -> int:
    log_path = configure_logging()
    logger.info('Web launcher starting (pid=%s, log=%s)', os.getpid(), log_path)
    try:
        exit_code = _run(argv)
    except KeyboardInterrupt:
        logger.info('Web launcher stopped by Ctrl+C')
        return 0
    except Exception:
        logger.exception('Web launcher terminated unexpectedly')
        raise
    logger.info('Web launcher exited with status %s', exit_code)
    return exit_code


if __name__ == '__main__':
    raise SystemExit(main())
