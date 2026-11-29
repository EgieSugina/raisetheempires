"""Gunicorn + Gevent WSGI entrypoint for the Raise the Empires gameplay server."""

from gevent import monkey
monkey.patch_all()

import importlib.util
import os
from pathlib import Path

os.environ.setdefault("ALLOW_MULTI_INSTANCE", "1")

_server_path = Path(__file__).resolve().parent / "empires-server.py"
_spec = importlib.util.spec_from_file_location("empires_server", _server_path)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

app = _mod.init_app(install_signals=False)
