"""Shared fixtures. Tests never read backend/.env."""

import importlib

import pytest

import app.config as config


@pytest.fixture
def no_env_file(monkeypatch, tmp_path):
    """Point the settings loader at a .env that does not exist."""
    monkeypatch.setattr(config, "ENV_FILE", tmp_path / "missing.env")


@pytest.fixture
def main(no_env_file):
    """The app.main module. Importing it reads settings (for CORS), so .env is hidden first."""
    return importlib.import_module("app.main")
