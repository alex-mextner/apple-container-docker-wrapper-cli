"""Tests for the `docker build` intercept + post-build storage GC (issue #1).

How these run: `python3 -m unittest discover -s tests` from the repo root.
The wrapper's backends are STUBBED — small shell scripts stand in for `mocker`
and Apple's `container` CLI (via the MOCKER_BIN / CONTAINER_BIN overrides the
wrapper already supports), so no real VM, image store, or daemon is touched.
The `container` stub logs every invocation, which is how the tests assert what
the GC did and did not do.

Invariants pinned here (ticket #1 acceptance criteria + PR #2 review):
* the build's exit code passes through untouched (incl. signal deaths -> 128+n)
* after a tagged build: builder stopped, dangling images pruned
* untagged build: image prune SKIPPED (its fresh image is dangling by design)
* builder deleted only when its rootfs outgrew the limit
* GC failures / wedged calls / missing `container` CLI never break the build
* a SIGTERM aimed at the wrapper reaches the mocker child (no orphaned build)
"""

import importlib.machinery
import importlib.util
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DOCKER_BIN = os.path.join(REPO_ROOT, "bin", "docker")


def load_wrapper():
    """Import bin/docker (no .py extension) as a fresh module instance."""
    loader = importlib.machinery.SourceFileLoader("docker_front_under_test", DOCKER_BIN)
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def write_script(path: str, body: str) -> str:
    with open(path, "w") as fh:
        fh.write("#!/bin/sh\n" + body)
    os.chmod(path, 0o755)
    return path


class BuildGcTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = self.tmp.name
        self.gc_log = os.path.join(self.dir, "gc.log")
        self.container_stub = write_script(
            os.path.join(self.dir, "container"),
            f'echo "$@" >> "{self.gc_log}"\nexit 0\n',
        )
        self.mocker_ok = write_script(os.path.join(self.dir, "mocker-ok"), "exit 0\n")
        self._saved_container_bin = os.environ.get("CONTAINER_BIN")
        os.environ["CONTAINER_BIN"] = self.container_stub
        self.addCleanup(self._restore_env)
        self.mod = load_wrapper()
        # Point the rootfs check into the sandbox — absent by default (=0 bytes).
        self.mod._BUILDER_ROOTFS = os.path.join(self.dir, "rootfs.ext4")

    def _restore_env(self):
        if self._saved_container_bin is None:
            os.environ.pop("CONTAINER_BIN", None)
        else:
            os.environ["CONTAINER_BIN"] = self._saved_container_bin

    def gc_calls(self):
        if not os.path.exists(self.gc_log):
            return []
        with open(self.gc_log) as fh:
            return [line.strip() for line in fh if line.strip()]

    # -- exit-code passthrough ------------------------------------------------
    def test_successful_build_exits_zero(self):
        self.assertEqual(self.mod.run_build(self.mocker_ok, ["-t", "x", "."]), 0)

    def test_failed_build_exit_code_passes_through(self):
        mocker = write_script(os.path.join(self.dir, "mocker-7"), "exit 7\n")
        self.assertEqual(self.mod.run_build(mocker, ["-t", "x", "."]), 7)
        # GC after a failed build is deliberate: a failed build grows the
        # cache too (see run_build docstring).
        self.assertEqual(self.gc_calls(), ["builder stop", "image prune"])

    def test_signal_killed_build_maps_to_128_plus_signum(self):
        mocker = write_script(os.path.join(self.dir, "mocker-kill"), "kill -KILL $$\n")
        self.assertEqual(self.mod.run_build(mocker, ["."]), 128 + signal.SIGKILL)

    # -- GC scoping (ticket #1 criteria 1 and 3) ------------------------------
    def test_tagged_build_stops_builder_and_prunes_images(self):
        self.mod.run_build(self.mocker_ok, ["-t", "x", "."])
        self.assertEqual(self.gc_calls(), ["builder stop", "image prune"])

    def test_untagged_build_skips_image_prune(self):
        self.mod.run_build(self.mocker_ok, ["."])
        self.assertEqual(self.gc_calls(), ["builder stop"])

    def test_help_invocation_skips_gc_entirely(self):
        self.mod.run_build(self.mocker_ok, ["--help"])
        self.assertEqual(self.gc_calls(), [])

    def test_build_has_tag_variants(self):
        has_tag = self.mod.build_has_tag
        for args in (["-t", "x"], ["-tx"], ["--tag", "x"], ["--tag=x"]):
            self.assertTrue(has_tag(args), args)
        for args in ([], ["."], ["--target", "x"], ["-f", "Dockerfile", "."]):
            self.assertFalse(has_tag(args), args)

    # -- builder delete threshold (ticket #1 criterion 2) ---------------------
    def test_small_builder_rootfs_is_kept(self):
        with open(self.mod._BUILDER_ROOTFS, "w") as fh:
            fh.write("x" * 4096)
        self.mod.run_build(self.mocker_ok, ["-t", "x", "."])
        self.assertNotIn("builder delete", self.gc_calls())

    def test_oversized_builder_rootfs_is_deleted(self):
        with open(self.mod._BUILDER_ROOTFS, "w") as fh:
            fh.write("x" * 4096)
        self.mod._BUILDER_ROOTFS_LIMIT = 0  # any allocated block is now over
        self.mod.run_build(self.mocker_ok, ["-t", "x", "."])
        # Pin order too: stop before delete, prune last.
        self.assertEqual(
            self.gc_calls(), ["builder stop", "builder delete", "image prune"]
        )

    def test_rootfs_exactly_at_limit_is_kept(self):
        with open(self.mod._BUILDER_ROOTFS, "w") as fh:
            fh.write("x" * 4096)
        # The gate is strictly "outgrew": size == limit must NOT delete.
        self.mod._BUILDER_ROOTFS_LIMIT = self.mod.allocated_bytes(
            self.mod._BUILDER_ROOTFS
        )
        self.mod.run_build(self.mocker_ok, ["-t", "x", "."])
        self.assertNotIn("builder delete", self.gc_calls())

    # -- best-effort contract -------------------------------------------------
    def test_gc_failure_never_alters_build_exit_code(self):
        write_script(self.container_stub, "echo boom >&2\nexit 3\n")
        self.assertEqual(self.mod.run_build(self.mocker_ok, ["-t", "x", "."]), 0)

    def test_wedged_gc_calls_share_one_time_budget(self):
        write_script(self.container_stub, "sleep 5\n")
        # Force the 3-call path (stop, delete, prune): rootfs present + limit 0.
        with open(self.mod._BUILDER_ROOTFS, "w") as fh:
            fh.write("x" * 4096)
        self.mod._BUILDER_ROOTFS_LIMIT = 0
        self.mod._GC_TIMEOUT_SECONDS = 1.0
        start = time.monotonic()
        rc = self.mod.run_build(self.mocker_ok, ["-t", "x", "."])
        elapsed = time.monotonic() - start
        self.assertEqual(rc, 0)
        # One SHARED deadline: the first wedged call eats the whole 1s budget
        # and the rest bail instantly (~1s total). A per-call timeout — the
        # regression this pins — would stack to ~3s and clear this bound; the
        # 0.7s slack absorbs subprocess-spawn jitter on a loaded machine.
        self.assertLess(elapsed, 1.7)

    def test_missing_container_cli_is_a_silent_noop(self):
        def missing(quiet=False):
            raise SystemExit(127)

        self.mod.find_container = missing
        self.assertEqual(self.mod.run_build(self.mocker_ok, ["-t", "x", "."]), 0)
        self.assertEqual(self.gc_calls(), [])

    # -- signal forwarding (wrapper as parent must not orphan the build) ------
    def test_sigterm_is_forwarded_to_the_build_child(self):
        pid_file = os.path.join(self.dir, "mocker.pid")
        mocker = write_script(
            os.path.join(self.dir, "mocker-sleep"),
            f'echo $$ > "{pid_file}"\nexec sleep 30\n',
        )
        env = dict(
            os.environ,
            MOCKER_BIN=mocker,
            CONTAINER_BIN=self.container_stub,
            HOME=self.dir,  # keeps the rootfs probe inside the sandbox
        )
        wrapper = subprocess.Popen([sys.executable, DOCKER_BIN, "build", "."], env=env)
        try:
            deadline = time.monotonic() + 10
            while not os.path.exists(pid_file) and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(os.path.exists(pid_file), "mocker stub never started")
            with open(pid_file) as fh:
                child_pid = int(fh.read().strip())
            wrapper.send_signal(signal.SIGTERM)
            rc = wrapper.wait(timeout=10)
        finally:
            if wrapper.poll() is None:
                wrapper.kill()
                wrapper.wait()
        self.assertEqual(rc, 128 + signal.SIGTERM)
        for _ in range(100):  # child must be gone, not orphaned
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            os.kill(child_pid, signal.SIGKILL)
            self.fail("mocker child survived the forwarded SIGTERM (orphaned build)")
        self.assertEqual(self.gc_calls(), [])  # a signalled build skips GC


if __name__ == "__main__":
    unittest.main()
