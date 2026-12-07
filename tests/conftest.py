import webbrowser

import pytest


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch):
    """A relay session opens its web UI at startup; tests must never launch a real browser."""
    monkeypatch.setattr(webbrowser, "open", lambda *args, **kwargs: True)


@pytest.fixture(autouse=True)
def private_data_dir(monkeypatch, tmp_path_factory):
    """Runtime files (such as the chat picked in the web UI) go to a fresh folder, never the user's own."""
    monkeypatch.setenv("WIN_GEMINI_DATA_DIR", str(tmp_path_factory.mktemp("data")))
