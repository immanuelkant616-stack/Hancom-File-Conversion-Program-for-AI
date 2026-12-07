"""Staging directories for the embedded editing engine."""

import os
import shutil
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def work_directory(*, prefix, dir=None):
    if os.name != "nt":
        with tempfile.TemporaryDirectory(prefix=prefix, dir=dir) as path:
            yield path
        return

    # Inherit the work folder's Windows ACL so the separate Hancom process can
    # access the staged data, including on Python versions using private temp ACLs.
    parent = Path(dir or tempfile.gettempdir()).resolve(strict=True)
    path = parent / f"{prefix}{uuid.uuid4().hex}"
    path.mkdir()
    try:
        yield str(path)
    finally:
        if path.resolve() != path or path.is_symlink():
            raise OSError(f"작업 폴더의 실제 위치가 바뀌었습니다. {path}")
        shutil.rmtree(path)
