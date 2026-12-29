"""Tests for progress reports and Cancel."""

import os
import shutil
import signal
import subprocess
import threading
import time
import traceback
import unittest
from pathlib import Path
from unittest.mock import patch

import noxkeep.container as container_module
import noxkeep.control as control_module
import noxkeep.remote as remote_module
import noxkeep.vault as vault_module
from noxkeep.control import Control, Progress
from noxkeep.errors import (
    CancelledError,
    RemoteError,
    TamperedError,
    VaultError,
    VaultStateError,
)
from noxkeep.remote import Remote

from tests.test_vault import VaultTestCase
from tests.test_vault_safety import install_fake_remote


def _proc_cmdlines_containing(needle):
    found = []
    for entry in Path("/proc").glob("[0-9]*"):
        try:
            raw = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if needle.encode() in raw.replace(b"\0", b" "):
            found.append(raw.replace(b"\0", b" ").decode(
                "utf-8", "replace"))
    return found


def _is_root():
    return hasattr(os, "geteuid") and os.geteuid() == 0


class ControlTestCase(VaultTestCase):
    # Helpers ---------------------------------------------------------

    def _cancel_on(self, step, path=None, seen=None):
        """Return (control, results) cancelling on first match."""
        results = {}

        def callback(progress):
            if seen is not None:
                seen.append(progress)
            if (progress.step == step
                    and (path is None or progress.path == path)
                    and "done" not in results):
                results["done"] = True
                results["cancel"] = control.cancel()

        control = Control(progress=callback)
        return control, results

    def _check_progress(self, events, file_steps):
        """Check order and numbers; ``file_steps`` is the order per file."""
        steps = [e.step for e in events]
        self.assertEqual(steps[0], "reading")
        by_path = {}
        for event in events:
            if event.step in file_steps:
                by_path.setdefault(event.path, []).append(
                    file_steps.index(event.step)
                )
        for path, order in by_path.items():
            self.assertEqual(order, sorted(order), path)
        if "finishing" in steps:
            first = steps.index("finishing")
            self.assertEqual(set(steps[first:]), {"finishing"})
        previous = 0
        for event in events:
            self.assertIsInstance(event, Progress)
            self.assertGreaterEqual(event.bytes_done, previous)
            self.assertLessEqual(event.bytes_done, event.bytes_total)
            self.assertLessEqual(event.files_done, event.files_total)
            self.assertLessEqual(event.file_done, event.file_total)
            previous = event.bytes_done
        last = events[-1]
        self.assertEqual(last.files_done, last.files_total)
        self.assertEqual(last.bytes_done, last.bytes_total)

    def _vault_with_files(self, names=("a.txt", "b.txt", "c.txt")):
        self.create()
        vault = self.open_it()
        for name in names:
            vault.upload(self.write_source(name, name.encode() * 4))
        return vault

    # 1. One Control for one operation -------------------------------

    def test_control_used_twice_raises_and_vault_still_works(self):
        self.create()
        vault = self.open_it()
        control = Control()
        self.assertEqual(vault.list_files(control=control), [])
        with self.assertRaises(ValueError):
            vault.list_files(control=control)
        self.assertEqual(vault.list_files(), [])
        self.assertEqual(
            vault.upload(self.write_source("x.txt", b"x")).done,
            ["x.txt"],
        )

    # 2. Cancel before the start -------------------------------------

    def test_cancel_before_start(self):
        vault, _source = self.make_uploaded_tree()
        before = self.cloud_snapshot()
        state_before = (self.vault_dir / "state.json").read_bytes()

        control = Control()
        self.assertTrue(control.cancel())
        self.assertTrue(control.cancelled)
        with self.assertRaises(CancelledError):
            vault.list_files(control=control)

        control = Control()
        self.assertTrue(control.cancel())
        with self.assertRaises(CancelledError):
            vault.upload(
                self.write_source("new.txt", b"new"), control=control)

        control = Control()
        self.assertTrue(control.cancel())
        with self.assertRaises(CancelledError):
            vault.restore(self.root / "restored", control=control)

        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(
            (self.vault_dir / "state.json").read_bytes(), state_before)
        self.assert_work_empty()

    # 3. Cancel in reading / encrypting / sending ---------------------

    def test_cancel_in_early_upload_steps(self):
        for step in ("reading", "encrypting", "sending"):
            with self.subTest(step=step):
                self.setUp()
                vault = self._vault_with_files()
                before = self.cloud_snapshot()
                state_before = (self.vault_dir / "state.json").read_bytes()
                uploaded_path = self.vault_dir / "uploaded.json"
                uploaded_before = (
                    uploaded_path.read_bytes()
                    if uploaded_path.exists() else None
                )
                source = self.make_tree(
                    self.root / "sources" / "batch",
                    {"one.txt": b"one", "two.txt": b"two",
                     "three.txt": b"three"},
                )
                control, results = self._cancel_on(step)
                with self.assertRaises(CancelledError):
                    vault.upload(source, control=control)
                self.assertTrue(results.get("done", False),
                                f"cancel not triggered in {step}")
                self.assertEqual(self.cloud_snapshot(), before)
                self.assertEqual(
                    (self.vault_dir / "state.json").read_bytes(),
                    state_before)
                if uploaded_before is None:
                    self.assertFalse(uploaded_path.exists())
                else:
                    self.assertEqual(uploaded_path.read_bytes(),
                                     uploaded_before)
                self.assert_work_empty()
                # Same upload without control works afterwards.
                report = vault.upload(source)
                self.assertEqual(report.failed, [])
                self.assertEqual(len(report.done), 3)

    # 4. Cancel after two of three files were sent --------------------

    def test_cancel_after_two_of_three_sent_deletes_them(self):
        vault = self._vault_with_files()
        before = self.cloud_snapshot()
        source = self.make_tree(
            self.root / "sources" / "batch",
            {"one.txt": b"one", "two.txt": b"two",
             "three.txt": b"three"},
        )
        control = Control()
        original = Remote.upload
        sent = {"count": 0}

        def wrapper(self_remote, local, name, **options):
            result = original(self_remote, local, name, **options)
            if not name.startswith("index/"):
                sent["count"] += 1
                if sent["count"] == 2:
                    control.cancel()
            return result

        with patch.object(Remote, "upload", wrapper), patch.object(
            vault_module, "_FILES_AT_ONCE", 1
        ):
            with self.assertRaises(CancelledError):
                vault.upload(source, control=control)
        self.assertEqual(sent["count"], 2)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()
        self.assertEqual(vault.upload(source).failed, [])

    # 5. Cancel during finishing --------------------------------------

    def test_cancel_during_finishing_is_too_late(self):
        self.create()
        vault = self.open_it()
        control, results = self._cancel_on("finishing")
        source = self.write_source("fin.txt", b"finishing")
        report = vault.upload(source, control=control)
        self.assertEqual(report.done, ["fin.txt"])
        self.assertIn("cancel", results)
        self.assertFalse(results["cancel"])
        self.assertFalse(control.cancelled)
        destination = self.root / "restored"
        vault.restore(destination, path="fin.txt")
        self.assertEqual((destination / "fin.txt").read_bytes(),
                         b"finishing")

    # 6. Cancel a slow send from another thread -----------------------

    def test_cancel_slow_send_from_thread(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("initial.txt", b"initial"))
        before = self.cloud_snapshot()
        data = os.urandom(8 * 1024 * 1024)
        source = self.write_source("big.bin", data)
        control = Control()
        errors = []

        def run():
            try:
                with patch.dict(os.environ, {"RCLONE_BWLIMIT": "2M"}):
                    vault.upload(source, control=control)
            except Exception as exc:  # noqa: BLE001 - checked below
                errors.append(exc)

        thread = threading.Thread(target=run)
        started = time.monotonic()
        thread.start()
        time.sleep(0.3)
        self.assertTrue(control.cancel())
        thread.join(timeout=3)
        elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive(), "upload did not stop quickly")
        self.assertLess(elapsed, 3)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], CancelledError)
        self.assertEqual(
            _proc_cmdlines_containing(str(self.root)), [])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()

    # 7. rclone ignoring SIGTERM --------------------------------------

    def test_rclone_ignoring_sigterm_is_killed(self):
        if shutil.which("rclone") is None:
            self.skipTest("rclone not available")
        bin_dir = self.root / "fakebin"
        bin_dir.mkdir()
        script = bin_dir / "rclone"
        script.write_text(
            "#!/bin/sh\n"
            "trap '' TERM\n"
            f"echo $$ > '{self.root}/pid'\n"
            "while :; do sleep 0.2; done\n"
        )
        script.chmod(0o755)
        remote = Remote(str(self.cloud_dir))
        control = Control()
        control.begin()
        remote.control = control
        errors = []

        def run():
            try:
                with patch.dict(
                    os.environ,
                    {"PATH": str(bin_dir) + os.pathsep
                     + os.environ["PATH"]},
                ):
                    remote.names("index")
            except Exception as exc:  # noqa: BLE001 - checked below
                errors.append(exc)

        def kill_script():
            """Leave no process behind if the test fails."""
            pid_file = self.root / "pid"
            if pid_file.exists() and _proc_cmdlines_containing(str(script)):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)

        self.addCleanup(kill_script)
        thread = threading.Thread(target=run, daemon=True)
        started = time.monotonic()
        thread.start()
        time.sleep(0.5)
        control.cancel()
        thread.join(timeout=8)
        elapsed = time.monotonic() - started
        self.assertFalse(thread.is_alive())
        self.assertLess(elapsed, 8)
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], CancelledError)
        self.assertEqual(_proc_cmdlines_containing(str(script)), [])
        # No process still running the script itself.
        remaining = [
            cmd for cmd in _proc_cmdlines_containing(str(self.root))
            if "fakebin" in cmd
        ]
        self.assertEqual(remaining, [])

    # 8. Cancelled restore in downloading / decrypting ----------------

    def test_cancelled_restore(self):
        for step in ("downloading", "decrypting"):
            with self.subTest(step=step):
                self.setUp()
                vault, _source = self.make_uploaded_tree()
                destination = self.root / "restored"
                results = {}

                def callback(progress):
                    if (progress.step == step
                            and progress.files_done >= 1
                            and "done" not in results):
                        results["done"] = True
                        results["cancel"] = control.cancel()

                control = Control(progress=callback)
                with self.assertRaises(CancelledError) as caught:
                    vault.restore(destination, control=control)
                self.assertTrue(results.get("done", False))
                report = caught.exception.report
                self.assertIsNotNone(report)
                self.assertEqual(len(report.done), 1)
                self.assertEqual(report.failed, [])
                # First file complete, second absent, no temp files.
                restored = sorted(
                    str(p.relative_to(destination))
                    for p in destination.rglob("*") if p.is_file()
                )
                self.assertEqual(restored, [report.done[0]])
                self.assertEqual(
                    (destination / report.done[0]).read_bytes(),
                    {
                        "tree/docs/a.txt": b"alpha",
                        "tree/docs/sub/b.txt": b"beta",
                        "tree/top.txt": b"top",
                    }[report.done[0]],
                )
                self.assertFalse(
                    any(".cloudvault-tmp-" in name
                        for name in restored))
                self.assert_work_empty()

    # 9. Cancel when restore has ended --------------------------------

    def test_cancel_after_restore_ended_returns_false(self):
        vault, _source = self.make_uploaded_tree()
        control = Control()
        vault.restore(self.root / "restored", control=control)
        self.assertFalse(control.cancel())
        self.assertFalse(control.cancelled)

    # 10. Upload progress ---------------------------------------------

    def test_upload_progress(self):
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "prog",
            {"a.txt": b"aaa", "b.bin": bytes(300_000), "empty": b""},
        )
        reliable = patch.object(
            container_module, "_file_system", return_value="btrfs"
        )
        with reliable, patch.object(vault_module, "_MIN_CTIME_AGE_NS", 0):
            events = []
            vault.upload(source, control=Control(events.append))
            self._check_progress(events, ["encrypting", "sending"])
            self.assertEqual(events[-1].bytes_total, 300_003)
            self.assertEqual(events[-1].files_total, 3)

            (source / "a.txt").write_bytes(b"changed")
            bad = self.write_file(source / "bad", b"secret")
            bad.chmod(0)
            events = []
            report = vault.upload(source, control=Control(events.append))
            bad.chmod(0o600)
        self.assertEqual(
            sorted(report.unchanged), ["prog/b.bin", "prog/empty"]
        )
        if not _is_root():
            self.assertEqual([p for p, _ in report.failed], ["prog/bad"])
        self._check_progress(events, ["encrypting", "sending"])
        self.assertEqual(events[-1].files_total, 4)

        events = []
        vault.list_files(control=Control(events.append))
        self.assertEqual({e.step for e in events}, {"reading"})

    # 11. Restore progress --------------------------------------------

    def test_restore_progress(self):
        vault, _source = self.make_uploaded_tree()
        events = []
        control = Control(progress=events.append)
        report = vault.restore(
            self.root / "restored", control=control)
        self.assertEqual(len(report.done), 3)
        self._check_progress(events, ["downloading", "decrypting"])

    # 12. Callback raising --------------------------------------------

    def test_raising_callback_is_swallowed_once(self):
        self.create()
        vault = self.open_it()
        calls = {"count": 0}

        def bad_callback(progress):
            calls["count"] += 1
            raise RuntimeError("callback boom")

        report = vault.upload(
            self.write_source("ok.txt", b"ok"),
            control=Control(progress=bad_callback))
        self.assertEqual(report.done, ["ok.txt"])
        self.assertEqual(calls["count"], 1)

    # 13. Callback throttling inside one step -------------------------

    def test_callback_throttled_in_sending(self):
        self.create()
        vault = self.open_it()
        events = []
        control = Control(progress=events.append)
        source = self.write_source("slow.bin", os.urandom(8 * 1024 * 1024))
        with patch.dict(os.environ, {"RCLONE_BWLIMIT": "4M"}):
            report = vault.upload(source, control=control)
        self.assertEqual(report.done, ["slow.bin"])
        sending = [e for e in events if e.step == "sending"]
        self.assertGreaterEqual(len(sending), 3)
        self.assertLessEqual(len(sending), 40)
        file_dones = [e.file_done for e in sending]
        self.assertGreater(max(file_dones), min(file_dones))
        self.assertEqual(events[-1].bytes_done, events[-1].bytes_total)

    # 14. RemoteError during upload with control ----------------------

    def test_remote_error_with_control_cleans_up(self):
        vault = self._vault_with_files()
        before = self.cloud_snapshot()
        source = self.make_tree(
            self.root / "sources" / "pair",
            {"first.txt": b"first", "second.txt": b"second"},
        )
        original = Remote.upload
        calls = {"count": 0}

        def flaky(self_remote, local, name, **options):
            calls["count"] += 1
            if calls["count"] == 2:
                raise RemoteError("simulated failure on second object")
            return original(self_remote, local, name, **options)

        with patch.object(Remote, "upload", flaky):
            with self.assertRaises(RemoteError):
                vault.upload(source, control=Control())
        self.assertEqual(calls["count"], 2)
        self.assertEqual(self.cloud_snapshot(), before)
        self.assert_work_empty()
        # Lock is free and vault usable again.
        self.assertEqual(vault.upload(source).failed, [])

    # 15. Plain-text error message with control ------------------------

    @unittest.skipIf(_is_root(), "root can write regardless of mode")
    def test_error_message_with_control_is_plain_text(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("initial.txt", b"initial"))
        objects = self.cloud_dir / "objects"
        os.chmod(self.cloud_dir, 0o500)
        os.chmod(objects, 0o500)
        try:
            with self.assertRaises(RemoteError) as caught:
                vault.upload(
                    self.write_source("blocked.txt", b"blocked"),
                    control=Control())
        finally:
            os.chmod(objects, 0o700)
            os.chmod(self.cloud_dir, 0o700)
        self.assertNotIn("{", str(caught.exception))
        self.assertTrue(str(caught.exception).strip())

    # 16. rclone command-line options ----------------------------------

    def _fake_rclone_run(self, control):
        real = shutil.which("rclone")
        if real is None:
            self.skipTest("rclone not available")
        self.create()
        vault = self.open_it()
        bin_dir = self.root / "fakebin"
        bin_dir.mkdir()
        log = self.root / "rclone-args.txt"
        script = bin_dir / "rclone"
        script.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" >> "{log}"\n'
            f'exec "{real}" "$@"\n'
        )
        script.chmod(0o755)
        env = {"PATH": str(bin_dir) + os.pathsep + os.environ["PATH"]}
        with patch.dict(os.environ, env):
            if control is None:
                vault.upload(self.write_source("plain.txt", b"plain"))
            else:
                vault.upload(
                    self.write_source("ctrl.txt", b"ctrl"),
                    control=control)
        self.assertTrue(log.exists())
        args = log.read_text(encoding="utf-8").splitlines()
        # Find the copyto invocation.
        idx = args.index("copyto") if "copyto" in args else -1
        self.assertNotEqual(idx, -1, f"no copyto in {args}")
        return args[idx:]

    def test_rclone_options_without_and_with_control(self):
        plain_args = self._fake_rclone_run(None)
        # Files are sent in threads with a control; the index is not.
        self.assertEqual(plain_args.count("copyto"), 2)
        self.assertEqual(plain_args.count("--use-json-log"), 1)
        last = len(plain_args) - plain_args[::-1].index("copyto")
        plain_args = plain_args[last:]
        self.assertNotIn("--use-json-log", plain_args)
        self.assertNotIn("--stats", plain_args)

        self.setUp()
        control_args = self._fake_rclone_run(Control())
        self.assertIn("--use-json-log", control_args)
        self.assertIn("--stats", control_args)
        self.assertIn("200ms", control_args)

    # 17. Operations in a second thread --------------------------------

    def test_operations_in_second_thread(self):
        vault, _source = self.make_uploaded_tree()

        def run(fn):
            result = {}

            def target():
                try:
                    result["value"] = fn()
                except Exception as exc:  # noqa: BLE001 - checked
                    result["error"] = exc

            thread = threading.Thread(target=target)
            thread.start()
            thread.join(timeout=8)
            self.assertFalse(thread.is_alive())
            if "error" in result:
                raise result["error"]
            return result["value"]

        self.assertEqual(len(run(lambda: vault.list_files())), 3)
        self.assertEqual(
            len(run(lambda: vault.list_files(control=Control()))), 3)
        report = run(lambda: vault.upload(
            self.write_source("thread.txt", b"thread")))
        self.assertEqual(report.done, ["thread.txt"])
        report = run(lambda: vault.upload(
            self.write_source("thread2.txt", b"thread2"),
            control=Control()))
        self.assertEqual(report.done, ["thread2.txt"])
        report = run(lambda: vault.restore(self.root / "restored"))
        self.assertEqual(len(report.done), 5)
        report = run(lambda: vault.restore(
            self.root / "restored2", control=Control()))
        self.assertEqual(len(report.done), 5)

    # 18. CancelledError hierarchy --------------------------------------

    def test_cancelled_error_not_vault_or_os_error(self):
        self.assertFalse(issubclass(CancelledError, VaultError))
        self.assertFalse(issubclass(CancelledError, OSError))
        self.assertTrue(issubclass(CancelledError, Exception))
        error = CancelledError("stopped")
        self.assertIsNone(error.report)

    # 19. Exact rules ---------------------------------------------------

    def test_second_operation_does_not_disturb_the_first(self):
        """A refused operation must not take away the running Control."""
        self.create()
        vault = self.open_it()
        refused = []

        def callback(progress):
            if progress.step in ("encrypting", "sending") and not refused:
                for control in (None, Control()):
                    with self.assertRaises(VaultStateError):
                        vault.list_files(control=control)
                refused.append(vault.remote.control)

        control = Control(callback)
        vault.upload(self.write_source("a.txt", b"a"), control=control)
        self.assertEqual(refused, [control])
        self.assertIsNone(vault.remote.control)

    def test_cancel_at_every_moment_of_an_upload(self):
        """True means nothing changed; False means a normal upload."""
        with install_fake_remote():
            self.create()
            vault = self.open_it()
            vault.upload(self.write_source("old.txt", b"old"))
            source = self.make_tree(
                self.root / "sources" / "tree", {"a": b"a", "b": b"b"}
            )
            outcomes = []
            moment = 0
            while True:
                control = Control()
                calls = []
                answers = []
                real_check = control.check

                def check():
                    calls.append(None)
                    if len(calls) == moment + 1:
                        answers.append(control.cancel())
                    real_check()

                before = self.cloud_snapshot()
                state = (self.vault_dir / "state.json").read_bytes()
                with patch.object(control, "check", check):
                    try:
                        report = vault.upload(source, control=control)
                    except CancelledError:
                        self.assertEqual(answers, [True], moment)
                        self.assertEqual(self.cloud_snapshot(), before)
                        self.assertEqual(
                            (self.vault_dir / "state.json").read_bytes(),
                            state,
                        )
                        self.assert_work_empty()
                        outcomes.append("cancelled")
                    else:
                        self.assertEqual(len(report.done), 2)
                        self.assertFalse(control.cancelled)
                        if not answers:
                            break
                        self.assertEqual(answers, [False], moment)
                        outcomes.append("finished")
                moment += 1
            self.assertGreater(outcomes.count("cancelled"), 5)
            self.assertGreater(outcomes.count("finished"), 0)
            self.assertEqual(outcomes, sorted(outcomes))

    def _cancel_after(self, name, control, answers):
        """Patch a function of vault.py: cancel right after it ran."""
        real = getattr(vault_module, name)

        def wrapper(*args, **kwargs):
            result = real(*args, **kwargs)
            answers.append(control.cancel())
            return result

        return patch.object(vault_module, name, wrapper)

    def test_cancel_just_before_the_point_of_no_return(self):
        vault = self._vault_with_files()
        before = self.cloud_snapshot()
        state = (self.vault_dir / "state.json").read_bytes()
        control, answers = Control(), []
        with self._cancel_after("write_index", control, answers):
            with self.assertRaises(CancelledError):
                vault.upload(self.write_source("n", b"n"), control=control)
        self.assertEqual(answers, [True])
        self.assertEqual(self.cloud_snapshot(), before)
        self.assertEqual(
            (self.vault_dir / "state.json").read_bytes(), state
        )
        self.assert_work_empty()

    def test_cancel_just_after_the_point_of_no_return(self):
        vault = self._vault_with_files()
        control, answers = Control(), []
        real = Remote.upload

        def upload(remote, local, name, **options):
            if name.startswith("index/"):
                answers.append(control.cancel())
            return real(remote, local, name, **options)

        with patch.object(Remote, "upload", upload):
            report = vault.upload(
                self.write_source("n", b"n"), control=control
            )
        self.assertEqual(answers, [False])
        self.assertEqual(report.done, ["n"])
        self.assertEqual(len(vault.list_files()), 4)

    def test_cancel_in_the_last_moment_without_anything_to_send(self):
        self.create()
        vault = self.open_it()
        empty = self.root / "sources" / "empty"
        empty.mkdir(parents=True)
        for name, call in (
            ("_add_broken_warnings", lambda c: vault.upload(
                empty, control=c)),
            ("_warn_broken_objects", lambda c: vault.list_files(
                control=c)),
        ):
            control = Control()
            real = getattr(vault_module.Vault, name)

            def wrapper(*args, real=real, control=control):
                real(*args)
                self.assertTrue(control.cancel())

            with self.subTest(name=name), patch.object(
                vault_module.Vault, name, wrapper
            ):
                with self.assertRaises(CancelledError):
                    call(control)

    def test_cancel_after_the_last_file_was_restored(self):
        self.create()
        vault = self.open_it()
        vault.upload(self.write_source("a", b"a"))
        control, answers = Control(), []
        with self._cancel_after("decrypt_file", control, answers):
            with self.assertRaises(CancelledError) as caught:
                vault.restore(self.root / "out", control=control)
        self.assertEqual(answers, [True])
        self.assertEqual(caught.exception.report.done, ["a"])

    def test_cancel_a_send_that_reports_nothing(self):
        bin_dir = self.root / "fakebin"
        bin_dir.mkdir()
        script = bin_dir / "rclone"
        script.write_text("#!/bin/sh\nexec sleep 10\n")
        script.chmod(0o755)
        remote = Remote(str(self.cloud_dir))
        control = Control()
        control.begin()
        remote.control = control
        timer = threading.Timer(0.3, control.cancel)
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        path = str(bin_dir) + os.pathsep + os.environ["PATH"]
        with patch.dict(os.environ, {"PATH": path}):
            with self.assertRaises(CancelledError):
                remote.upload(self.write_source("a", b"a"), "objects/a")
        self.assertLess(time.monotonic() - started, 3)

    def test_reports_inside_a_step_are_limited(self):
        events = []
        control = Control(events.append)
        control.begin()
        control.plan(1, 100_000)
        control.start_file("a", 100_000)
        control.step("sending", 100_000)
        started = time.monotonic()
        for number in range(1, 100_001):
            control.advance(number)
        control.finish_file()
        control.end()
        allowed = (time.monotonic() - started) / 0.1 + 4
        self.assertLessEqual(len(events), allowed)
        self.assertEqual(events[-1].bytes_done, 100_000)
        self.assertEqual(events[-1].files_done, 1)

    def _with_fake(self, body):
        """Put a fake rclone first on PATH; return a begun Control."""
        bin_dir = self.root / "fakebin"
        bin_dir.mkdir(exist_ok=True)
        script = bin_dir / "rclone"
        script.write_text("#!/bin/sh\n" + body)
        script.chmod(0o755)
        path = str(bin_dir) + os.pathsep + os.environ["PATH"]
        patcher = patch.dict(os.environ, {"PATH": path})
        patcher.start()
        self.addCleanup(patcher.stop)
        control = Control()
        control.begin()
        return control

    def _cancel_soon(self, control, seconds=0.3):
        timer = threading.Timer(seconds, control.cancel)
        timer.start()
        self.addCleanup(timer.cancel)

    def test_cancel_after_the_output_has_ended(self):
        control = self._with_fake("exec >&- 2>&-\nexec sleep 10\n")
        remote = Remote(str(self.cloud_dir))
        remote.control = control
        self._cancel_soon(control)
        started = time.monotonic()
        with self.assertRaises(CancelledError):
            remote.download("objects/a", self.root / "out", 10)
        self.assertLess(time.monotonic() - started, 3)
        self.assertFalse((self.root / "out").exists())

    def test_errors_do_not_hold_the_command(self):
        for call in ("names", "upload", "download"):
            control = self._with_fake("exec sleep 10\n")
            remote = Remote("secret-remote:folder")
            remote.control = control
            self._cancel_soon(control, 0.25)
            arguments = {
                "names": ("index",),
                "upload": (self.write_source("a", b"a"), "objects/a"),
                "download": ("objects/a", self.root / "out", 10),
            }[call]
            with self.subTest(call=call):
                with self.assertRaises(CancelledError) as caught:
                    getattr(remote, call)(*arguments)
                text = "".join(traceback.format_exception(caught.exception))
                self.assertNotIn("secret-remote", text)
                self.assertIsNone(caught.exception.__context__)

    def test_error_output_uses_little_memory(self):
        line = b'{"level":"notice","msg":"x","stats":{"bytes":7}}\n'
        seen = []

        def used(text):
            sent = remote_module._sent_bytes(text)
            seen.append(sent)
            return sent is not None

        output = remote_module._ErrorOutput(used)
        output.feed(line[:10])
        output.feed(line[10:] + line * 1000 + b"plain\n")
        self.assertEqual(output.rest(), b"plain\n")
        self.assertEqual(seen[:2], [7, 7])
        for _ in range(100):
            output.feed(b"y" * 100_000)
        output.feed(b"\n" + b"z" * 200_000 + b"\nthe end\n")
        self.assertLessEqual(len(output.rest()), 64 * 1024)
        self.assertTrue(output.rest().endswith(b"the end\n"))

    def test_many_short_error_lines_are_fast(self):
        output = remote_module._ErrorOutput(None)
        started = time.monotonic()
        output.feed(b"\n" * 1_000_000)
        output.feed(b"the end")
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(output.rest().endswith(b"\nthe end"))

    def test_report_of_a_restore_with_an_odd_error(self):
        """The report is exact even if another error came first."""
        vault, _source = self.make_uploaded_tree()
        control = Control()
        real = vault_module.decrypt_file
        calls = []

        def decrypt(*args, **kwargs):
            calls.append(None)
            if len(calls) == 2:
                control.cancel()
                raise MemoryError
            return real(*args, **kwargs)

        with patch.object(vault_module, "decrypt_file", decrypt):
            with self.assertRaises(CancelledError) as caught:
                vault.restore(self.root / "out", control=control)
        self.assertEqual(len(caught.exception.report.done), 1)
        self.assertIsInstance(caught.exception.__cause__, MemoryError)

    def test_statistics_do_not_push_out_the_error(self):
        control = self._with_fake(
            """echo '{"level":"error","msg":"disk full"}' >&2
line='{"level":"notice","msg":"x","stats":{"bytes":1}}'
yes "$line" | head -n 20000 >&2
exit 1
"""
        )
        remote = Remote(str(self.cloud_dir))
        remote.control = control
        with self.assertRaises(RemoteError) as caught:
            remote.upload(self.write_source("a", b"a"), "objects/a")
        self.assertTrue(str(caught.exception).endswith(": disk full"))

    def test_download_with_a_control_has_a_size_limit(self):
        control = self._with_fake("exec yes\n")
        remote = Remote(str(self.cloud_dir))
        remote.control = control
        with self.assertRaises(TamperedError):
            remote.download("objects/a", self.root / "out", 1000)
        self.assertFalse((self.root / "out").exists())

    def test_helper_that_keeps_the_pipes_open(self):
        """All output arrives, and nobody waits for the helper."""
        control = self._with_fake(
            "sleep 6 &\nhead -c 300000 /dev/zero\necho note >&2\n"
        )
        remote = Remote(str(self.cloud_dir))
        remote.control = control
        started = time.monotonic()
        remote.download("objects/a", self.root / "out", 300_000)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((self.root / "out").stat().st_size, 300_000)

    def test_output_is_read_to_its_end(self):
        """rclone may end while its last output is still unread."""
        control = Control()
        control.begin()
        output = []

        def slowly(chunk):
            output.append(chunk)
            time.sleep(0.5)

        code, errors = remote_module._watch(
            ["sh", "-c", "echo a; sleep 0.1; echo b; echo c >&2; exit 7"],
            control,
            on_output=slowly,
        )
        self.assertEqual(b"".join(output), b"a\nb\n")
        self.assertEqual((code, errors), (7, b"c\n"))

    def test_exit_in_the_callback_does_not_end_the_clean_up(self):
        self.create()
        vault = self.open_it()
        before = self.cloud_snapshot()
        source = self.make_tree(
            self.root / "sources" / "tree", {n: b"x" for n in "abcd"}
        )

        def callback(progress):
            if progress.files_done == 3 or progress.step == "cleaning up":
                raise SystemExit(1)

        with patch.object(control_module, "_INTERVAL", 0):
            with self.assertRaises(SystemExit):
                vault.upload(source, control=Control(callback))
        self.assertEqual(self.cloud_snapshot(), before)

    def _replace_files(self, control, delete):
        """Upload changed files while ``delete`` replaces the real one."""
        self.create()
        vault = self.open_it()
        names = "abcde"
        source = self.make_tree(
            self.root / "sources" / "tree", {n: b"x" for n in names}
        )
        vault.upload(source)
        for name in names:
            (source / name).write_bytes(b"new")
        with patch.object(Remote, "delete", delete):
            report = vault.upload(source, control=control)
        self.assertEqual(len(report.done), 5)
        self.assertEqual(len(vault.list_files()), 5)
        return vault, report

    def test_finishing_gives_up_after_three_failures(self):
        control = Control()
        calls = []

        def delete(remote, name):
            self.assertTrue(control.deleting)
            calls.append(name)
            raise RemoteError("no answer")

        warnings = []
        real = vault_module.Vault._cleanup_after_upload

        def clean_up(vault, *args, **options):
            real(vault, *args, **options)
            warnings.extend(vault.warnings)

        with patch.object(
            vault_module.Vault, "_cleanup_after_upload", clean_up
        ):
            self._replace_files(control, delete)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(warnings), 1)
        self.assertIn("up to 5 replaced files", warnings[0])

    def test_finishing_can_skip_the_deleting(self):
        control = Control()
        calls = []

        def delete(remote, name):
            calls.append(name)
            control.skip_clean_up()

        self._replace_files(control, delete)
        self.assertEqual(len(calls), 1)
        self.assertFalse(control.cancelled)

    def test_cancel_after_an_error_was_chosen(self):
        """Once the error is on its way out, a cancel is too late."""
        vault = self._vault_with_files(("a",))
        for method, call in (
            ("names", lambda c: vault.list_files(control=c)),
            ("sizes", lambda c: vault.list_files(control=c)),
        ):
            control = Control()
            real = control.close
            answers = []

            def close(real=real, control=control, answers=answers):
                result = real()
                answers.append(control.cancel())
                return result

            with (
                self.subTest(method=method),
                patch.object(control, "close", close),
                patch.object(
                    Remote, method, side_effect=RemoteError("gone")
                ),
                self.assertRaises(RemoteError),
            ):
                call(control)
            self.assertEqual(answers, [False])

    def test_clean_up_counts_deleted_files(self):
        events = []
        control = Control(events.append)
        self._cancel_at_third_file(control, lambda remote, name: None)
        self.assertEqual(events[-1].step, "cleaning up")
        self.assertEqual((events[-1].file_done, events[-1].file_total), (2, 2))

    def test_clean_up_does_not_count_failures(self):
        events = []
        control = Control(events.append)

        def delete(remote, name):
            raise RemoteError("no answer")

        self._cancel_at_third_file(control, delete)
        self.assertEqual((events[-1].file_done, events[-1].file_total), (0, 2))

    def test_second_interrupt_while_stopping(self):
        proc = subprocess.Popen(
            ["sh", "-c", "trap '' TERM; while :; do sleep 0.1; done"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(0.2)
        with patch.object(
            remote_module, "_ended", side_effect=KeyboardInterrupt
        ):
            with self.assertRaises(KeyboardInterrupt):
                remote_module._stop(proc)
        self.assertIsNotNone(proc.returncode)

    def _cancel_at_third_file(self, control, delete):
        """Cancel an upload when two objects are sent."""
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "tree", {n: b"x" for n in "abc"}
        )
        real = Remote.upload
        sent = []

        def upload(remote, local, name, **options):
            real(remote, local, name, **options)
            sent.append(name)
            if len(sent) == 2:
                control.cancel()

        with patch.object(Remote, "upload", upload), patch.object(
            Remote, "delete", delete
        ), patch.object(vault_module, "_FILES_AT_ONCE", 1):
            with self.assertRaises(CancelledError):
                vault.upload(source, control=control)
        return vault

    def test_clean_up_can_be_skipped(self):
        events = []
        control = Control(events.append)
        deleted = []

        def delete(remote, name):
            deleted.append(name)
            control.skip_clean_up()

        vault = self._cancel_at_third_file(control, delete)
        self.assertEqual(len(deleted), 1)
        self.assertEqual(len(vault.warnings), 1)
        self.assertTrue(vault.warnings[0].startswith("up to 1 encrypted"))
        self.assertEqual(events[-1].step, "cleaning up")
        self.assertEqual(events[-1].file_total, 2)

    def test_hanging_call_of_the_clean_up_ends(self):
        control = self._with_fake("exec sleep 10\n")
        remote = Remote(str(self.cloud_dir))
        remote.control = control
        control.clean_up()
        started = time.monotonic()
        with patch.object(remote_module, "_CLEAN_UP_CALL_SECONDS", 0.3):
            with self.assertRaises(RemoteError):
                remote.delete("objects/a")
        timer = threading.Timer(0.3, control.skip_clean_up)
        timer.start()
        with self.assertRaises(RemoteError):
            remote.delete("objects/a")
        self.assertLess(time.monotonic() - started, 5)

    def test_cancel_wins_over_an_error(self):
        vault = self._vault_with_files(("a",))
        for name, call in (
            ("list", lambda c: vault.list_files(control=c)),
            ("upload", lambda c: vault.upload(
                self.write_source("n", b"n"), control=c)),
            ("restore", lambda c: vault.restore(
                self.root / "out", control=c)),
        ):
            control = Control()

            def names(remote, folder, control=control):
                self.assertTrue(control.cancel())
                raise RemoteError("the network is gone")

            with self.subTest(name=name), patch.object(
                Remote, "names", names
            ):
                with self.assertRaises(CancelledError) as caught:
                    call(control)
                self.assertIsInstance(
                    caught.exception.__cause__, RemoteError
                )
                if name == "restore":
                    self.assertEqual(caught.exception.report.done, [])

    def test_cancel_between_unchanged_files(self):
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "tree", {str(n): b"" for n in range(20)}
        )
        for name in ("_is_unchanged", "lstat"):
            control = Control()
            calls = []

            def stop(*args, control=control, calls=calls, **kwargs):
                calls.append(args)
                if len(calls) == 5:
                    control.cancel()
                return True if name == "_is_unchanged" else real(*args)

            real = os.lstat
            target = vault_module if name == "_is_unchanged" else None
            with self.subTest(name=name):
                patcher = (
                    patch.object(vault_module, name, stop)
                    if target
                    else patch.object(
                        vault_module.os, "lstat", self._only_in(source, stop)
                    )
                )
                with patcher, self.assertRaises(CancelledError):
                    vault.upload(source, control=control)
                self.assertEqual(len(calls), 5)

    @staticmethod
    def _only_in(folder, replacement):
        """Replace ``os.lstat`` only for the files in ``folder``."""
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if Path(path).parent == folder:
                return replacement(path)
            return real(path, *args, **kwargs)

        return lstat

    def test_cancel_from_a_signal_handler(self):
        """A handler may run while this thread holds the lock."""
        control = Control()
        control.begin()
        with control._lock:
            self.assertTrue(control.cancel())

    def test_commit_refuses_a_cancelled_control(self):
        control = Control()
        control.begin()
        self.assertTrue(control.cancel())
        with self.assertRaises(CancelledError):
            control.commit()
        control = Control()
        control.begin()
        control.commit()
        self.assertFalse(control.cancel())
        control.check()

    def test_commit_and_cancel_exclude_each_other(self):
        for _ in range(300):
            control = Control()
            control.begin()
            barrier = threading.Barrier(2)
            answers = []

            def cancel():
                barrier.wait()
                answers.append(control.cancel())

            thread = threading.Thread(target=cancel)
            thread.start()
            barrier.wait()
            try:
                control.commit()
                committed = True
            except CancelledError:
                committed = False
            thread.join()
            self.assertEqual(answers, [not committed])

    def test_cancel_while_reading_gives_an_empty_report(self):
        vault, _source = self.make_uploaded_tree()
        control, _results = self._cancel_on("reading")
        with self.assertRaises(CancelledError) as caught:
            vault.restore(self.root / "out", control=control)
        self.assertEqual(caught.exception.report.done, [])
        self.assertFalse((self.root / "out").exists())

    def test_cancel_while_walking_a_folder(self):
        self.create()
        vault = self.open_it()
        source = self.make_tree(
            self.root / "sources" / "tree", {str(n): b"" for n in range(50)}
        )
        control = Control()
        seen = []
        real = vault_module._is_temp_name

        def is_temp_name(name):
            seen.append(name)
            if len(seen) == 10:
                control.cancel()
            return real(name)

        with patch.object(vault_module, "_is_temp_name", is_temp_name):
            with self.assertRaises(CancelledError):
                vault.upload(source, control=control)
        self.assertEqual(len(seen), 10)

    def test_clean_up_is_reported(self):
        self.create()
        vault = self.open_it()
        events = []

        def callback(progress):
            events.append(progress.step)
            if progress.step in ("encrypting", "sending"):
                control.cancel()

        control = Control(callback)
        with self.assertRaises(CancelledError):
            vault.upload(self.write_source("a", b"a"), control=control)
        self.assertEqual(events[-1], "cleaning up")

    def test_fetching_counts_for_half_of_a_file(self):
        events = []
        control = Control(events.append)
        with patch.object(control_module, "_INTERVAL", 0):
            control.begin()
            control.plan(2, 200)
            control.start_file("a", 100)
            for step in ("fetching", "encrypting", "sending"):
                control.step(step, 10)
                control.advance(5)
                control.advance(10)
            control.finish_file()
            # Without fetching, sending counts for all of it.
            control.start_file("b", 100)
            control.step("sending", 10)
            control.advance(5)
        self.assertEqual(
            [event.bytes_done for event in events],
            [0, 0, 25, 50, 50, 50, 50, 50, 75, 100, 100, 100, 150],
        )

    def test_files_at_the_same_time(self):
        def on_the_way(path, done):
            return Progress("sending", path, done, 100, 0, 1, done, 100)

        events = []
        control = Control(events.append)
        with patch.object(control_module, "_INTERVAL", 0):
            control.begin()
            control.plan(3, 300)
            control.under_way([on_the_way("a", 10), on_the_way("b", 80)])
            # The smaller part of the bytes was counted for "a".
            control.count_file(100)
            control.under_way([on_the_way("b", 80), on_the_way("c", 90)])
            control.count_file(100)
            control.under_way([on_the_way("c", 90)])
            control.count_file(100)
        self.assertEqual(
            [event.bytes_done for event in events],
            [0, 90, 100, 270, 270, 290, 300],
        )
        self.assertEqual(
            [event.path for event in events],
            ["", "a", "a", "b", "b", "c", "c"],
        )
        self.assertEqual(events[-1].files_done, 3)
        control.cancel()
        with self.assertRaises(CancelledError):
            control.under_way([on_the_way("c", 90)])

    def test_a_part_reports_through_the_whole(self):
        events = []
        whole = Control(events.append)
        whole.begin()
        part = whole.part(3, 30, 10, 100)
        part.begin()
        part.plan(2, 20)
        part.start_file("a", 10)
        part.finish_file()
        part.end()
        last = events[-1]
        self.assertEqual((last.files_done, last.files_total), (4, 10))
        self.assertEqual((last.bytes_done, last.bytes_total), (40, 100))

    def test_a_failing_callback_is_not_called_by_the_next_part(self):
        calls = []

        def callback(progress):
            calls.append(progress)
            raise RuntimeError

        whole = Control(callback)
        for _ in range(2):
            whole.part(0, 0, 1, 1).step("reading")
        self.assertEqual(len(calls), 1)

    def test_a_cancel_of_the_whole_ends_the_part(self):
        for method in ("check", "commit"):
            whole = Control()
            whole.begin()
            part = whole.part(0, 0, 1, 1)
            part.begin()
            getattr(part, method)()
            self.assertTrue(whole.cancel())
            late = whole.part(0, 0, 1, 1)
            late.begin()
            with self.subTest(method=method):
                with self.assertRaises(CancelledError):
                    getattr(late, method)()
                if method == "commit":
                    # It is too late for this part, not for the whole.
                    part.check()
                    part.commit()

    def test_a_part_shares_the_end_of_the_clean_up(self):
        whole = Control()
        part = whole.part(0, 0, 1, 1)
        self.assertFalse(part.clean_up_skipped)
        whole.skip_clean_up()
        self.assertTrue(part.clean_up_skipped)
        part.start_deleting()
        self.assertTrue(whole.deleting)
        whole.part(0, 0, 1, 1)
        self.assertFalse(whole.deleting)

    def test_json_messages_of_rclone(self):
        prefix = "rclone copyto failed with exit code 1"
        error = b'{"level":"error","msg":"no\\n  space"}\n'
        stats = b'{"level":"notice","msg":"s","stats":{"bytes":1}}\n'
        notice = b'{"level":"notice","msg":"note"}\n'
        for output, expected in (
            (error + stats, ": no space"),
            (error + notice, ": no space"),
            (notice + stats, ": note"),
            (stats, ""),
            (stats + stats[:20], ""),
            (b"first\nlast\n\n", ": last"),
            (b"", ""),
        ):
            with self.subTest(output=output):
                self.assertEqual(
                    str(Remote._failure("copyto", 1, output)),
                    prefix + expected,
                )
        text = str(Remote._failure("copyto", 1, b"x" * 5_000_000))
        self.assertEqual(len(text), 500)


if __name__ == "__main__":
    unittest.main()
