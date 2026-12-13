from win_gemini_cli import diagnostics
from win_gemini_cli.sessions import SessionRegistry


def test_preference_fallback_takeover_and_mismatch(tmp_path, monkeypatch):
    folder = tmp_path / "demo"
    diagnostics.remember(tmp_path, folder, {"browser_id": "work", "first_port": 17337})
    fallback = {"browser_id": "personal", "first_port": 17338}
    diagnostics.remember(tmp_path, folder, fallback)
    assert diagnostics.profile(tmp_path, folder)["preferred"] == "work"
    assert not diagnostics.profile(tmp_path, tmp_path)
    diagnostics.remember(tmp_path, folder, {**fallback, "takeover": True})
    assert diagnostics.profile(tmp_path, folder)["preferred"] == "personal"
    registry = SessionRegistry(tmp_path / "sessions")
    registry.register(folder, 17337)
    monkeypatch.setattr(diagnostics, "_listening", lambda port: port == 17337)
    try:
        assert "excludes this port" in diagnostics.report(tmp_path, folder)
        registry.update(browser_id="work", first_port=17337)
        report = diagnostics.report(tmp_path, folder)
        assert "excludes" not in report and "browser_id=work first_port=17337" in report
    finally:
        registry.close()
