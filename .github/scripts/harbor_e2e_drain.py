"""Drain this nightly's Harbor trials before Zellij closes their panes."""

import os
import select
import signal
import time
from contextlib import ExitStack
from pathlib import Path


def process_role(argv):
    names = [arg.rsplit(b"/", 1)[-1] for arg in argv[:4]]
    if names[:1] == [b"bash"] and names[1:2] in (
        [b"run_harbor_worker.sh"], [b"run_harbor_registry.sh"], [b"harboropik.sh"],
    ):
        return "dispatcher"
    # Console scripts have a Python interpreter in argv[0] on Linux.
    if names and names[0].startswith(b"python"):
        names = names[1:]
    if (names[:2] in ([b"harbor", b"run"], [b"enable_track_harbor.py", b"run"])
            or names[:3] == [b"opik", b"harbor", b"run"]):
        return "trial"
    return None


def matches(proc, role, scope):
    try:
        argv = (proc / "cmdline").read_bytes().split(b"\0")
        return process_role(argv) == role and scope.issubset(
            (proc / "environ").read_bytes().split(b"\0")
        )
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return False


def run_handles(role, scope, stack, known=()):
    handles = {}
    for proc in Path("/proc").glob("[0-9]*"):
        pid = int(proc.name)
        if pid in known:
            continue
        try:
            # Pin the identity before inspecting /proc. A recycled PID can
            # never redirect a signal to its new owner.
            fd = os.pidfd_open(pid)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            continue
        if matches(proc, role, scope):
            stack.callback(os.close, fd)
            handles[pid] = fd
        else:
            os.close(fd)
    return handles


def send(handles, sig):
    for fd in handles.values():
        try:
            signal.pidfd_send_signal(fd, sig)
        except ProcessLookupError:
            pass


def wait_for_exit(handles, deadline):
    poll = select.poll()
    for fd in handles.values():
        poll.register(fd, select.POLLIN)
    remaining = len(handles)
    while remaining and (seconds := deadline - time.monotonic()) > 0:
        for fd, _ in poll.poll(int(seconds * 1000) + 1):
            poll.unregister(fd)
            remaining -= 1


def main():
    output = os.environb[b"OUTPUT_PATH"]
    session = os.environb[b"ZELLIJ_SESSION_NAME"]
    if not session or not os.path.isabs(output) or not os.path.isdir(output):
        return
    scope = {b"OUTPUT_PATH=" + output, b"RUN_ID=" + session}
    with ExitStack() as stack:
        # Keep panes open and prevent another claim/attempt while the Python
        # CLI handles TERM and awaits the remote sandbox close.
        dispatchers = {}
        deadline = time.monotonic() + 20
        try:
            # A worker may have forked its harboropik.sh child during the scan.
            while time.monotonic() < deadline:
                new = run_handles("dispatcher", scope, stack, known=dispatchers)
                if not new:
                    break
                dispatchers.update(new)
                send(new, signal.SIGSTOP)
            trials = run_handles("trial", scope, stack)
            send(trials, signal.SIGTERM)
            wait_for_exit(trials, deadline)
        finally:
            send(dispatchers, signal.SIGTERM)
            send(dispatchers, signal.SIGCONT)
        wait_for_exit(dispatchers, deadline)


if __name__ == "__main__":
    main()
