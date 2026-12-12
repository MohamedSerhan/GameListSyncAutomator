"""Windowless scheduled entry point with durable output and exit status."""
import datetime
import os
from pathlib import Path
import subprocess
import sys


def main() -> int:
    data_dir = Path.home() / ".glsa"
    data_dir.mkdir(parents=True, exist_ok=True)
    python = Path(sys.executable).with_name("python.exe")
    with (data_dir / "sync.log").open("a", encoding="utf-8") as output:
        output.write(f"\n=== Sync started {datetime.datetime.now().astimezone().isoformat()} ===\n")
        output.flush()
        env = dict(os.environ, PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8")
        try:
            result = subprocess.run(
                [str(python), "-c", "from glsa.scheduled_auth import run; run()",
                 "sync", "--force", "--with-backloggd"],
                stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=3500,
            )
            code = result.returncode
        except Exception as error:
            output.write(f"Scheduled sync failed: {error}\n")
            code = 1
        output.write(f"=== Sync finished with exit code {code} ===\n")
        return code


if __name__ == "__main__":
    raise SystemExit(main())
