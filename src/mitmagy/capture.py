"""Keep concurrent runs independent and expose the most recent full request."""

import fcntl
import os
import shutil
import tempfile
from pathlib import Path


def start_run(directory: Path) -> Path:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix="run-", dir=directory))


def latest_run(directory: Path) -> Path:
    latest = directory / "latest"
    return latest.resolve() if latest.is_symlink() else directory


def publish_run(run: Path) -> None:
    link = run.parent / f".latest-{os.getpid()}"
    link.symlink_to(run.name)
    link.replace(run.parent / "latest")


def finish_run(run: Path) -> None:
    # Only completed runs can be pruned. Concurrent launchers serialize the directory scan.
    with (run.parent / ".cleanup.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        (run / ".finished").touch()
        finished = sorted(run.parent.glob("run-*/.finished"), key=lambda p: p.stat().st_mtime, reverse=True)
        latest = latest_run(run.parent)
        for marker in finished[4:]:
            if marker.parent != latest:
                shutil.rmtree(marker.parent)
