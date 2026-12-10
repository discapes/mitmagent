"""Keep concurrent runs independent, record what each one sent, and expose the most recent full request."""

import fcntl
import json
import os
import shutil
import tempfile
import time
from pathlib import Path

RETENTION_DAYS = 14


def start_run(directory: Path, info: dict | None = None) -> Path:
    """Create a run directory and record who started it, so a live run is never pruned."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="run-", dir=directory))
    (run / "run.json").write_text(json.dumps({"started": time.time(), "pid": os.getpid(), **(info or {})}))
    return run


def latest_run(directory: Path) -> Path:
    return (directory / "latest").resolve()


def publish_run(run: Path) -> None:
    link = run.parent / f".latest-{os.getpid()}"
    link.symlink_to(run.name)
    link.replace(run.parent / "latest")


def run_info(run: Path) -> dict:
    try:
        return json.loads((run / "run.json").read_text())
    except (OSError, ValueError):
        return {}


def last_activity(run: Path) -> float:
    return max(path.stat().st_mtime for path in (run, *run.iterdir()))


def _alive(pid: object) -> bool:
    if not isinstance(pid, int):
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def finish_run(run: Path) -> None:
    """Mark the run finished and delete runs idle for longer than the retention period."""
    # Concurrent launchers serialize the directory scan.
    with (run.parent / ".cleanup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        (run / ".finished").touch()
        cutoff = time.time() - RETENTION_DAYS * 86400
        latest = latest_run(run.parent)
        for old in run.parent.glob("run-*"):
            if old in (run, latest):
                continue
            finished = (old / ".finished").exists() or not _alive(run_info(old).get("pid"))
            if finished and last_activity(old) < cutoff:
                shutil.rmtree(old, ignore_errors=True)
