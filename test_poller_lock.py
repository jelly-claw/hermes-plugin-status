"""Single-poller guard: machine-wide flock per Status account.

Regression for the Dec 2026 duplicate-poller incident: the gateway multiplex
auto-enabled the status platform for a freshly cloned group-agent profile
while the plugin bootstrap was still writing that profile's
``platforms.status.enabled: false`` — two live adapters polled one shared
status-backend and dispatched every inbound message twice.

Run with the Hermes venv python (see README "Tests").
"""
import os
import pathlib
import sys
import tempfile

sys.path.insert(0, os.path.expanduser(os.environ.get("HERMES_AGENT_DIR", "~/.hermes/hermes-agent")))
import hermes_bootstrap  # noqa: E402,F401  activates Hermes' isolated runtime (core deps)

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from status.adapter import acquire_poller_lock, poller_lock_path, release_poller_lock  # noqa: E402
from status import adapter as _adapter  # noqa: E402

KEY = "test-key-uid-0123456789abcdef"
KEY2 = "test-key-uid-fedcba9876543210"


def test_second_holder_for_same_account_is_blocked():
    if _adapter.fcntl is None:
        print("SKIP (no flock on this platform)")
        return
    with tempfile.TemporaryDirectory() as home:
        fd1 = acquire_poller_lock(KEY, home=home)
        assert fd1 is not None and fd1 >= 0  # first adapter wins
        fd2 = acquire_poller_lock(KEY, home=home)
        assert fd2 is None  # duplicate poller refused — the incident, reproduced
        release_poller_lock(fd1)


def test_lock_released_on_disconnect_is_reacquirable():
    if _adapter.fcntl is None:
        print("SKIP (no flock on this platform)")
        return
    with tempfile.TemporaryDirectory() as home:
        fd1 = acquire_poller_lock(KEY, home=home)
        release_poller_lock(fd1)  # disconnect()/process-death path
        fd2 = acquire_poller_lock(KEY, home=home)
        assert fd2 is not None and fd2 >= 0
        release_poller_lock(fd2)


def test_different_accounts_never_contend():
    if _adapter.fcntl is None:
        print("SKIP (no flock on this platform)")
        return
    with tempfile.TemporaryDirectory() as home:
        fd1 = acquire_poller_lock(KEY, home=home)
        fd2 = acquire_poller_lock(KEY2, home=home)
        assert fd1 is not None and fd1 >= 0
        assert fd2 is not None and fd2 >= 0
        release_poller_lock(fd1)
        release_poller_lock(fd2)


def test_release_is_idempotent_and_none_safe():
    release_poller_lock(None)  # must not raise
    release_poller_lock(-1)    # lockless-platform sentinel


def test_lock_path_is_stable_per_account_and_shared_across_homes():
    with tempfile.TemporaryDirectory() as root:
        a = poller_lock_path(KEY, home=os.path.join(root, "homeA"))
        b = poller_lock_path(KEY, home=os.path.join(root, "homeB"))
        c = poller_lock_path(KEY2, home=os.path.join(root, "homeA"))
        assert a != c            # different accounts never share a lock
        assert a.name != c.name
        assert a.name == b.name  # same account -> same lock FILENAME everywhere...
        assert a != b            # ...the home only shifts the root in tests;
        # in production every home resolves to the SAME default root, so a and b
        # are the identical path — that is what makes the guard machine-wide:
        # multiplex profiles contend on one file.


def test_stale_lock_file_never_blocks():
    # A killed holder leaves the file behind; the kernel dropped its flock.
    if _adapter.fcntl is None:
        print("SKIP (no flock on this platform)")
        return
    with tempfile.TemporaryDirectory() as home:
        fd1 = acquire_poller_lock(KEY, home=home)
        release_poller_lock(fd1)
        fd2 = acquire_poller_lock(KEY, home=home)  # file still exists on disk here
        assert fd2 is not None and fd2 >= 0
        release_poller_lock(fd2)
