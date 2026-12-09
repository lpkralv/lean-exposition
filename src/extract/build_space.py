"""Disk budget for Lean subprocesses that create artifacts on the state volume."""

import os
from pathlib import Path
import shutil
import signal
import subprocess


MIB = 1024 ** 2
RESERVE = 512 * MIB


def check_space(directory, estimate):
    free = shutil.disk_usage(directory).free
    if free < estimate + RESERVE:
        raise ValueError(f"Insufficient free space on {directory}: {free // MIB} MiB available, "
                         f"estimated build {estimate // MIB} MiB plus {RESERVE // MIB} MiB reserve. "
                         "Choose --state-dir on a volume with more free space.")


def run_build(argv, directory, output, *, env=None):
    """Stop Lake and its Lean workers if actual writes eat into the reserve."""
    check_space(directory, 0)
    with subprocess.Popen(argv, cwd=directory, stdout=output, stderr=subprocess.STDOUT,
                          start_new_session=True, env=env) as lake:
        try:
            while True:
                try:
                    return lake.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    if shutil.disk_usage(directory).free < RESERVE:
                        raise ValueError(f"Stopped build on {Path(directory)} to preserve the "
                                         f"{RESERVE // MIB} MiB reserve. Choose another --state-dir.")
        except BaseException:
            try:
                os.killpg(lake.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
