"""Keep domain and application code independent of concrete adapters."""
from __future__ import annotations

import ast
import unittest

from tests.support import REPO_ROOT


class LayerDependencyTests(unittest.TestCase):
    def test_domain_and_application_do_not_import_adapters(self):
        forbidden = {'infrastructure', 'interfaces', 'resources',
                     'fastapi', 'PyQt5', 'cv2', 'pyads', 'uvicorn'}
        for layer in ('domain', 'application'):
            banned = forbidden | ({'application'} if layer == 'domain' else set())
            for path in (REPO_ROOT / 'src' / layer).rglob('*.py'):
                tree = ast.parse(path.read_bytes(), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        names = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom) and node.level == 0:
                        names = [node.module]
                    else:
                        continue
                    for name in names:
                        self.assertNotIn(name.partition('.')[0], banned,
                                         f'{path}:{node.lineno} imports {name}')
