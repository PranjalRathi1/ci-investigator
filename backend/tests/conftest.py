"""Shared fixtures. Tests never read backend/.env and can never reach a live LLM."""

import importlib
import os
from pathlib import Path

import pytest

import app.config as config

# Before any test module is imported: no settings may come from the developer's backend/.env, and
# no live-LLM switch or key may leak in from the shell. (Fixtures below re-apply this per test.)
config.ENV_FILE = Path(os.devnull + ".missing.env")
for _key in ("ALLOW_LIVE_LLM", "OPENAI_API_KEY"):
    os.environ.pop(_key, None)


@pytest.fixture(autouse=True)
def _never_live(monkeypatch):
    monkeypatch.delenv("ALLOW_LIVE_LLM", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)


@pytest.fixture
def no_env_file(monkeypatch, tmp_path):
    """Point the settings loader at a .env that does not exist."""
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "missing.env")


@pytest.fixture
def main(no_env_file):
    """The app.main module. Importing it reads settings (for CORS), so .env is hidden first."""
    return importlib.import_module("app.main")


@pytest.fixture
def store(monkeypatch):
    """An in-memory database: every app.db.repo function is replaced by tests/fake_store.py."""
    from tests.fake_store import FakeStore

    fake = FakeStore()
    fake.install(monkeypatch)
    return fake
