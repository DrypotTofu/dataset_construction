from __future__ import annotations

import logging
import unittest
from logging.handlers import RotatingFileHandler
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from interfaces.web import launcher
from infrastructure.config.service_logging import (
    LOG_BACKUP_COUNT,
    LOG_MAX_BYTES,
    UVICORN_LOG_CONFIG,
    configure_logging,
)
from tests.support import workspace_tmp


def managed_handlers() -> list[logging.Handler]:
    return [handler for handler in logging.getLogger().handlers
            if getattr(handler, '_datacollection_web_handler', False)]


def close_managed_handlers() -> None:
    root = logging.getLogger()
    for handler in managed_handlers():
        root.removeHandler(handler)
        handler.close()


def socket_context(listener: SimpleNamespace) -> MagicMock:
    context = MagicMock()
    context.__enter__.return_value = listener
    return context


class WebServiceLoggingTests(unittest.TestCase):
    def test_console_and_rotating_file_receive_records(self):
        with workspace_tmp('web-logging-') as folder:
            try:
                path = configure_logging(folder)
                logging.getLogger('tests.web_service').info('persistent-check')
                for handler in managed_handlers():
                    handler.flush()
                self.assertIn('persistent-check', path.read_text(encoding='utf-8'))
                files = [handler for handler in managed_handlers()
                         if isinstance(handler, RotatingFileHandler)]
                self.assertEqual(len(files), 1)
                self.assertEqual(files[0].maxBytes, LOG_MAX_BYTES)
                self.assertEqual(files[0].backupCount, LOG_BACKUP_COUNT)
                self.assertEqual(files[0].encoding, 'utf-8')
                self.assertFalse(UVICORN_LOG_CONFIG['disable_existing_loggers'])
            finally:
                close_managed_handlers()

    def test_repeated_configuration_replaces_owned_handlers(self):
        with workspace_tmp('web-logging-') as folder:
            try:
                first = configure_logging(folder)
                second = configure_logging(folder)
                self.assertNotEqual(first, second)
                self.assertEqual(len(managed_handlers()), 2)
            finally:
                close_managed_handlers()


class WebLauncherTests(unittest.TestCase):
    def test_reused_service_respects_no_browser(self):
        listener = SimpleNamespace(setsockopt=lambda *args: None,
                                   bind=lambda address: (_ for _ in ()).throw(OSError()))
        with (workspace_tmp('web-launcher-') as folder,
              patch.object(launcher, 'configure_logging', return_value=folder / 'test.log'),
              patch.object(launcher.socket, 'socket',
                           return_value=socket_context(listener)),
              patch.object(launcher, '_running_here', return_value=True),
              patch.object(launcher.webbrowser, 'open') as open_browser):
            self.assertEqual(launcher.main(['--no-browser']), 0)
            open_browser.assert_not_called()
            self.assertEqual(launcher.main([]), 0)
            open_browser.assert_called_once_with('http://127.0.0.1:8765/')

    def test_fresh_service_does_not_start_browser_thread_with_no_browser(self):
        listener = SimpleNamespace(setsockopt=lambda *args: None, bind=lambda address: None)
        server = SimpleNamespace(started=True, run=lambda sockets: None)
        with (workspace_tmp('web-launcher-') as folder,
              patch.object(launcher, 'configure_logging', return_value=folder / 'test.log'),
              patch.object(launcher.socket, 'socket',
                           return_value=socket_context(listener)),
              patch.object(launcher, 'create_app', return_value=object()),
              patch.object(launcher.uvicorn, 'Config', return_value=object()) as config,
              patch.object(launcher.uvicorn, 'Server', return_value=server),
              patch.object(launcher.threading, 'Thread') as thread):
            self.assertEqual(launcher.main(['--no-browser']), 0)
            thread.assert_not_called()
            self.assertEqual(config.call_args.kwargs['log_config'], UVICORN_LOG_CONFIG)

    def test_unexpected_launcher_exception_is_logged_and_reraised(self):
        with (workspace_tmp('web-launcher-') as folder,
              patch.object(launcher, 'configure_logging',
                           side_effect=lambda: configure_logging(folder)),
              patch.object(launcher, '_run', side_effect=RuntimeError('injected-failure'))):
            try:
                with self.assertRaisesRegex(RuntimeError, 'injected-failure'):
                    launcher.main([])
                for handler in managed_handlers():
                    handler.flush()
                path = next(folder.glob('web_*.log'))
                text = path.read_text(encoding='utf-8')
                self.assertIn('Web launcher terminated unexpectedly', text)
                self.assertIn('RuntimeError: injected-failure', text)
            finally:
                close_managed_handlers()
