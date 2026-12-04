"""Select supported Runfield tasks from the checked-in Terminal-Bench 2.1 list."""

import argparse
from pathlib import Path

TASK_LIST = Path(__file__).resolve().parents[2] / "Tasks/Terminal-bench-2/harbor_terminalbench21_tasks.txt"
EXCLUDED = {
    "install-windows-3.11", "qemu-alpine-ssh", "qemu-startup",
    "break-filter-js-from-html", "crack-7z-hash", "feal-differential-cryptanalysis",
    "feal-linear-cryptanalysis", "vulnerable-secret",
}


def select_tasks(requested):
    allowed = [name for name in TASK_LIST.read_text().splitlines() if name and name not in EXCLUDED]
    if not requested:
        return allowed
    selected = [name.strip() for name in requested.split(",")]
    if not all(name in allowed for name in selected):
        raise ValueError("selection contains an unknown or excluded Terminal-Bench task")
    if len(set(selected)) != len(selected):
        raise ValueError("selection contains duplicate tasks")
    return selected


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tasks", default="")
    args = parser.parse_args()
    try:
        print("\n".join(select_tasks(args.tasks)))
    except ValueError as error:
        parser.error(str(error))
