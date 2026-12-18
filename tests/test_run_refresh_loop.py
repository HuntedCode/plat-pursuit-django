"""run_refresh_loop.py finds the project from its own location, so the checkout can live in any folder.

It used to name one absolute folder on one machine, and stopped working when the checkout moved.
"""

import importlib.util
import logging
from pathlib import Path

import dotenv
from django.conf import settings


def _load_script(monkeypatch):
    """Run the script's module level without its side effects (it reads .env and sets up logging on import)."""
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: None)
    spec = importlib.util.spec_from_file_location("run_refresh_loop", Path(settings.BASE_DIR) / "run_refresh_loop.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_project_root_is_the_folder_the_script_is_in(monkeypatch):
    module = _load_script(monkeypatch)
    assert Path(module.PROJECT_ROOT) == Path(settings.BASE_DIR)
    assert (Path(module.PROJECT_ROOT) / "manage.py").is_file()


def test_interpreter_is_the_environment_inside_the_project(monkeypatch):
    module = _load_script(monkeypatch)
    assert Path(module.VENV_PYTHON) == Path(settings.BASE_DIR) / "venv" / "Scripts" / "python.exe"
