from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
import xml.etree.ElementTree as ET

from glsa import scheduler, scheduled_run


def test_schedule_uses_windowless_launcher_and_escaped_paths(tmp_path):
    home = tmp_path / "user & space"
    home.mkdir()
    captured = {}
    def register(args, **kwargs):
        captured["xml"] = Path(args[args.index("/XML") + 1]).read_text(encoding="utf-16")
        return SimpleNamespace(returncode=0)
    with patch.object(Path, "home", return_value=home), patch.object(scheduler.subprocess, "run", side_effect=register):
        assert scheduler.create_scheduled_task("09:00")[0]
    root = ET.fromstring(captured["xml"])
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find(".//t:Command", ns).text.endswith("pythonw.exe")
    assert "scheduled_run.py" in root.find(".//t:Arguments", ns).text
    assert root.find(".//t:WorkingDirectory", ns).text == str(home / ".glsa")


def test_runner_logs_and_preserves_failure_exit_code(tmp_path):
    with patch.object(Path, "home", return_value=tmp_path), patch.object(scheduled_run.subprocess, "run", return_value=SimpleNamespace(returncode=7)) as run:
        assert scheduled_run.main() == 7
    assert run.call_args.kwargs["env"]["PYTHONIOENCODING"] == "utf-8"
    assert run.call_args.kwargs["stdin"] == scheduled_run.subprocess.DEVNULL
    assert "exit code 7" in (tmp_path / ".glsa" / "sync.log").read_text()
