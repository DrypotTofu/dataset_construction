"""Stage the authoritative configuration in wheel and sdist builds."""
from pathlib import Path
from shutil import copyfile

from setuptools.command.build_py import build_py


class BuildPy(build_py):
    def _configs(self):
        return sorted(
            path for path in Path('config').rglob('*')
            if path.is_file() and path.suffix.lower() in ('.yaml', '.yml', '.json')
        )

    def get_source_files(self):
        return [*super().get_source_files(), 'tools/packaging/build_py.py',
                *(str(path) for path in self._configs())]

    def run(self):
        super().run()
        if self.editable_mode:
            return
        target = Path(self.build_lib) / 'resources' / 'configs'
        configs = {path.relative_to('config'): path for path in self._configs()}
        # Repeated builds may reuse this build directory. Drop removed templates.
        for path in target.rglob('*'):
            if path.is_file() and path.relative_to(target) not in configs:
                path.unlink()
        for relative, source in configs.items():
            output = target / relative
            output.parent.mkdir(parents=True, exist_ok=True)
            copyfile(source, output)
