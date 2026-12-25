"""Offline integration: real guard marker writer -> dashboard data and page, synthetic home only."""
import importlib.util
import io
import os
from pathlib import Path
import tempfile
from unittest.mock import patch


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def check(home):
    guard = load("app-subagent-guard")
    dash = load("usage-history")
    seen = Path(guard.SEEN_DIR)
    assert seen.is_relative_to(home) and dash.HOME == home
    assert dash.guard_warning() is None and not seen.exists()
    known = {"cli", "sdk-cli", "claude-vscode", "claude-desktop", "claude-desktop-3p", "local-agent", "local_agent"}
    for value in known:
        guard.note_entrypoint({"CLAUDE_CODE_ENTRYPOINT": value})
    assert {f.name for f in seen.iterdir()} == dash.KNOWN_GUARD_MARKERS
    assert dash.guard_warning() is None

    def dispatch(value, term="other"):
        stream = io.BytesIO(b"synthetic-session-data" * 6000)
        env = {"CLAUDE_CODE_ENTRYPOINT": value, "TERM_PROGRAM": term}
        assert not guard.is_app_session(env)
        assert guard.main(env, stream) == 0 and not stream.read()   # advisory only; still drain large input

    signal = seen / "desktop-cli.signal"
    for value in ("cli", "sdk-cli"):
        dispatch(value)
        dispatch("claude-vscode", "claude-desktop")
        assert dash.guard_warning() is None
        dispatch(value, "claude-desktop")       # already in the ordinary CLI inventory
        dispatch(value, "claude-desktop")
        assert signal.read_bytes() == b"" and dash.guard_warning() == "desktop"
        signal.unlink()

    for value in ("Claude-Desktop", "(exempt: MERGE_PR_SESSION=1)", "", "unfamiliar-" * 100):
        dispatch(value)
        assert dash.guard_warning() == "unknown"
        next(f for f in seen.iterdir() if f.name not in dash.KNOWN_GUARD_MARKERS).unlink()
        assert dash.guard_warning() is None

    dispatch("private-launcher/<sensitive>")
    with patch("builtins.open", side_effect=AssertionError("opened a marker")):
        assert dash.guard_warning() == "unknown"
    dispatch("cli", "claude-desktop")
    with patch.object(dash, "HERE", home):   # no local configuration or live scripts
        extra = dash.load_extra()
    assert extra["guardWarning"] == "both"
    for app in (True, False):
        data = dash.build([], 1, {}, app, extra)
        page = dash.page_html(data)
        assert data["guardWarning"] == dash.GUARD_WARNINGS["both"] and data["guardWarning"] in page
        assert all(x not in page for x in ("private-launcher", "synthetic-session-data", home, "desktop-cli.signal"))
    assert "guardWarning" not in dash.build([], 1, extra={"guardWarning": "untrusted-text"})

    signal.unlink()
    for f in seen.iterdir():
        f.unlink()

    def refuse_signal(path, *args, **kwargs):
        if Path(path) == signal:
            raise PermissionError("private-path")
        return open_file(path, *args, **kwargs)

    open_file = open
    with patch("builtins.open", side_effect=refuse_signal):
        dispatch("cli", "claude-desktop")   # signal failure neither blocks nor suppresses ordinary inventory
    assert dash.guard_warning() is None and any(f.is_file() for f in seen.iterdir())
    signal.mkdir()
    assert dash.guard_warning() is None    # ignore directories even with a marker name
    with patch.object(dash.os, "scandir", side_effect=PermissionError("private-path")):
        assert dash.guard_warning() == "unchecked"
    for i in range(35):
        (seen / str(i)).touch()
    assert dash.guard_warning() == "unchecked"


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home, USERPROFILE=home,
                                                           APPDATA=home, LOCALAPPDATA=home, QUOTA_STATE_DIR=home):
        check(home)
    print("Guard entrypoint advisories passed")
