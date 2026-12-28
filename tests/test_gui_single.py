"""Tests for the single window helper."""

import os
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from cloudvault.gui.single import Single


class SingleTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.runtime = self.base / "run"
        self.runtime.mkdir()
        self._patch = patch.dict(
            os.environ,
            {"XDG_RUNTIME_DIR": str(self.runtime)},
        )
        self._patch.start()
        self.addCleanup(self._patch.stop)

    def make_vault(self, name="vault1"):
        path = self.base / name
        path.mkdir(parents=True, exist_ok=True)
        return path

    def make_single(self, folder):
        single = Single(folder)
        self.addCleanup(single.release)
        return single

    def cloudvault_dir(self):
        return self.runtime / "cloudvault"

    def pairs(self):
        folder = self.cloudvault_dir()
        if not folder.is_dir():
            return [], []
        return (
            sorted(folder.glob("*.lock")),
            sorted(folder.glob("*.sock")),
        )

    def assert_one_pair(self):
        locks, socks = self.pairs()
        self.assertEqual(len(locks), 1)
        self.assertEqual(len(socks), 1)
        self.assertEqual(locks[0].stem, socks[0].stem)
        pattern = r"[0-9a-f]{24}"
        self.assertRegex(locks[0].name, rf"^{pattern}\.lock$")
        self.assertRegex(socks[0].name, rf"^{pattern}\.sock$")
        return locks[0], socks[0]

    def sock_path(self):
        _, socks = self.pairs()
        self.assertEqual(len(socks), 1)
        return socks[0]

    def assert_listener(self, single):
        self.assertIsNotNone(single.listener)
        self.assertIsInstance(single.listener, socket.socket)
        self.assertFalse(single.listener.getblocking())

    def make_show(self, seen, result=True):
        def show(token):
            seen.append(token)
            return result

        return show

    def claim_by_answering(self, first, second, show,
                           token="", seconds=3.0):
        outcome = {}

        def run():
            try:
                outcome["value"] = second.claim(
                    token=token, seconds=seconds
                )
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10.0
        while thread.is_alive() and time.monotonic() < deadline:
            first.answer(show)
            time.sleep(0.01)
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive(),
                         "second claim did not finish")
        if "error" in outcome:
            raise outcome["error"]
        self.assertIn("value", outcome)
        return outcome["value"]

    def stranger(self, data=None):
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(2.0)
        try:
            client.connect(str(self.sock_path()))
            if data is not None:
                client.sendall(data)
        finally:
            client.close()

    def test_init_claims_nothing(self):
        single = self.make_single(self.make_vault())
        self.assertIsNone(single.listener)
        self.assertEqual(list(self.cloudvault_dir().iterdir()), [])

    def test_first_claim(self):
        first = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        self.assert_listener(first)
        lock, sock = self.assert_one_pair()
        self.assertTrue(lock.is_file())
        self.assertTrue(sock.is_socket())
        mode = stat.S_IMODE(
            self.cloudvault_dir().stat().st_mode
        )
        self.assertEqual(mode, 0o700)

    def test_second_claim_false_and_token_abc(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen), token="abc"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, ["abc"])
        self.assertIsNone(second.listener)
        self.assert_listener(first)
        self.assert_one_pair()
        first.answer(self.make_show(seen))
        self.assertEqual(seen, ["abc"])

    def test_second_claim_default_token_is_empty(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen)
        )
        self.assertIs(result, False)
        self.assertEqual(seen, [""])

    def test_second_claim_seconds_zero_when_answered(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        started = time.monotonic()
        result = self.claim_by_answering(
            first, second, self.make_show(seen),
            token="x", seconds=0.0
        )
        elapsed = time.monotonic() - started
        self.assertIs(result, False)
        self.assertEqual(seen, ["x"])
        self.assertLess(elapsed, 3.0)

    def test_token_with_unprintable_chars_becomes_empty(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen),
            token="ab\x00cd\x07\x1b\x7f"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, [""])

    def test_printable_token_passes_unchanged(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen),
            token="vault-1_2.3"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, ["vault-1_2.3"])

    def test_two_waiters_are_each_answered(self):
        first = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        waiters = [
            ("one", self.make_single(self.make_vault()), "one"),
            ("two", self.make_single(self.make_vault()), "two"),
        ]
        seen = []
        outcomes = {}

        def run(key, single, token):
            try:
                outcomes[key] = single.claim(
                    token=token, seconds=3.0
                )
            except BaseException as exc:
                outcomes[key] = exc

        threads = [
            threading.Thread(
                target=run, args=(key, single, token), daemon=True
            )
            for key, single, token in waiters
        ]
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10.0
        while any(t.is_alive() for t in threads):
            if time.monotonic() >= deadline:
                break
            first.answer(self.make_show(seen))
            time.sleep(0.01)
        for thread in threads:
            thread.join(timeout=1.0)
        for thread in threads:
            self.assertFalse(thread.is_alive())
        self.assertIs(outcomes["one"], False)
        self.assertIs(outcomes["two"], False)
        self.assertEqual(sorted(seen), ["one", "two"])
        for _, single, _ in waiters:
            self.assertIsNone(single.listener)

    def test_different_folders_do_not_disturb_each_other(self):
        first = self.make_single(self.make_vault("vault1"))
        other = self.make_single(self.make_vault("vault2"))
        self.assertIs(first.claim(), True)
        self.assertIs(other.claim(), True)
        self.assert_listener(first)
        self.assert_listener(other)
        locks, socks = self.pairs()
        self.assertEqual(len(locks), 2)
        self.assertEqual(len(socks), 2)
        self.assertEqual(len({p.stem for p in socks}), 2)
        second = self.make_single(self.make_vault("vault1"))
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen), token="abc"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, ["abc"])
        self.assert_listener(other)

    def test_symlink_to_same_folder_is_same(self):
        vault = self.make_vault()
        link = self.base / "link1"
        link.symlink_to(vault, target_is_directory=True)
        first = self.make_single(vault)
        second = self.make_single(link)
        self.assertIs(first.claim(), True)
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen)
        )
        self.assertIs(result, False)
        self.assertEqual(seen, [""])
        self.assert_one_pair()

    def test_dotdot_path_to_same_folder_is_same(self):
        vault = self.make_vault()
        sub = self.base / "sub"
        sub.mkdir()
        alias = sub / ".." / "vault1"
        first = self.make_single(vault)
        second = self.make_single(alias)
        self.assertIs(first.claim(), True)
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen)
        )
        self.assertIs(result, False)
        self.assert_one_pair()

    def test_leftover_socket_file_is_replaced(self):
        vault = self.make_vault()
        first = self.make_single(vault)
        self.assertIs(first.claim(), True)
        lock, sock = self.assert_one_pair()
        first.release()
        self.assertFalse(sock.exists())
        dummy = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        dummy.bind(str(sock))
        dummy.close()
        self.assertTrue(sock.exists())
        if not lock.exists():
            lock.touch()
        second = self.make_single(vault)
        self.assertIs(second.claim(), True)
        self.assert_listener(second)
        third = self.make_single(vault)
        seen = []
        result = self.claim_by_answering(
            second, third, self.make_show(seen), token="abc"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, ["abc"])

    def test_release_removes_sock_and_allows_new_claim(self):
        vault = self.make_vault()
        first = self.make_single(vault)
        self.assertIs(first.claim(), True)
        _, sock = self.assert_one_pair()
        first.release()
        self.assertIsNone(first.listener)
        self.assertFalse(sock.exists())
        second = self.make_single(vault)
        self.assertIs(second.claim(), True)
        self.assert_listener(second)
        self.assert_one_pair()

    def test_release_can_be_called_twice(self):
        first = self.make_single(self.make_vault("vault1"))
        self.assertIs(first.claim(), True)
        _, sock = self.assert_one_pair()
        first.release()
        first.release()
        self.assertIsNone(first.listener)
        self.assertFalse(sock.exists())
        never = self.make_single(self.make_vault("vault2"))
        never.release()
        never.release()
        self.assertIsNone(never.listener)

    def test_answer_with_nobody_waiting_does_nothing(self):
        first = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        first.answer(self.make_show(seen))
        self.assertEqual(seen, [])
        self.assert_listener(first)

    def test_answer_after_release_does_nothing(self):
        first = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        first.release()
        seen = []
        first.answer(self.make_show(seen))
        self.assertEqual(seen, [])

    def test_stranger_connect_and_close_does_not_call_show(self):
        vault = self.make_vault()
        first = self.make_single(vault)
        self.assertIs(first.claim(), True)
        self.stranger()
        seen = []
        first.answer(self.make_show(seen))
        self.assertEqual(seen, [])
        second = self.make_single(vault)
        result = self.claim_by_answering(
            first, second, self.make_show(seen), token="abc"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, ["abc"])

    def test_stranger_garbage_does_not_call_show(self):
        vault = self.make_vault()
        first = self.make_single(vault)
        self.assertIs(first.claim(), True)
        self.stranger(b"garbage")
        seen = []
        first.answer(self.make_show(seen))
        self.assertEqual(seen, [])
        second = self.make_single(vault)
        result = self.claim_by_answering(
            first, second, self.make_show(seen), token="abc"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, ["abc"])

    def test_unanswered_first_gives_none_with_seconds_zero(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        started = time.monotonic()
        result = second.claim(token="", seconds=0.0)
        elapsed = time.monotonic() - started
        self.assertIsNone(result)
        self.assertIsNone(second.listener)
        self.assertGreaterEqual(elapsed, 1.0)
        self.assertLess(elapsed, 7.0)

    def test_ending_first_retries_until_release(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        show = self.make_show(seen, result=False)
        outcome = {}

        def run():
            try:
                outcome["value"] = second.claim(
                    token="", seconds=6.0
                )
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        started = time.monotonic()
        thread.start()
        released = False
        deadline = started + 10.0
        while thread.is_alive() and time.monotonic() < deadline:
            first.answer(show)
            if not released and time.monotonic() - started > 0.4:
                first.release()
                released = True
            time.sleep(0.01)
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        if "error" in outcome:
            raise outcome["error"]
        self.assertIs(outcome["value"], True)
        self.assertTrue(seen)
        self.assert_listener(second)
        self.assertIsNone(first.listener)

    def test_ending_first_gives_none_after_seconds(self):
        first = self.make_single(self.make_vault())
        second = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        seen = []
        started = time.monotonic()
        result = self.claim_by_answering(
            first, second, self.make_show(seen, result=False),
            seconds=0.5
        )
        elapsed = time.monotonic() - started
        self.assertIsNone(result)
        self.assertTrue(seen)
        self.assertIsNone(second.listener)
        self.assertGreaterEqual(elapsed, 0.3)
        self.assertLess(elapsed, 3.0)

    def test_unusable_runtime_dir_falls_back(self):
        cases = [
            ("empty", ""),
            ("relative", "relative/run"),
            ("missing", str(self.runtime / "missing")),
        ]
        for label, value in cases:
            with self.subTest(label=label):
                with patch.dict(
                    os.environ, {"XDG_RUNTIME_DIR": value}
                ):
                    single = self.make_single(self.make_vault())
                    self.assertIs(single.claim(), True)
                    self.assertIsNone(single.listener)
        with self.subTest(label="unset"):
            with patch.dict(os.environ, clear=True):
                single = self.make_single(self.make_vault())
                self.assertIs(single.claim(), True)
                self.assertIsNone(single.listener)
                seen = []
                single.answer(self.make_show(seen))
                self.assertEqual(seen, [])

    def test_cloudvault_symlink_falls_back(self):
        target = self.base / "real-cloudvault"
        target.mkdir(mode=0o700)
        (self.runtime / "cloudvault").symlink_to(
            target, target_is_directory=True
        )
        single = self.make_single(self.make_vault())
        self.assertIs(single.claim(), True)
        self.assertIsNone(single.listener)

    def test_cloudvault_file_falls_back(self):
        (self.runtime / "cloudvault").write_text("")
        single = self.make_single(self.make_vault())
        self.assertIs(single.claim(), True)
        self.assertIsNone(single.listener)

    def test_cloudvault_with_other_permissions_falls_back(self):
        folder = self.cloudvault_dir()
        folder.mkdir()
        for mode in (0o755, 0o751, 0o750, 0o777):
            with self.subTest(mode=oct(mode)):
                folder.chmod(mode)
                single = self.make_single(self.make_vault())
                self.assertIs(single.claim(), True)
                self.assertIsNone(single.listener)
        folder.chmod(0o700)

    def test_existing_private_cloudvault_is_used(self):
        folder = self.cloudvault_dir()
        folder.mkdir()
        folder.chmod(0o700)
        first = self.make_single(self.make_vault())
        self.assertIs(first.claim(), True)
        self.assert_listener(first)
        self.assert_one_pair()
        mode = stat.S_IMODE(folder.stat().st_mode)
        self.assertEqual(mode, 0o700)

    def test_move_to_free_folder(self):
        vault1 = self.make_vault("vault1")
        vault2 = self.make_vault("vault2")
        first = self.make_single(vault1)
        self.assertIs(first.claim(), True)
        _, old_sock = self.assert_one_pair()
        self.assertIs(first.move(vault2), True)
        self.assertIs(first.move(vault2), True)
        self.assert_listener(first)
        self.assertFalse(old_sock.exists())
        _, socks = self.pairs()
        self.assertEqual(len(socks), 1)
        self.assertNotEqual(socks[0], old_sock)
        old_new = self.make_single(vault1)
        self.assertIs(old_new.claim(), True)
        second = self.make_single(vault2)
        seen = []
        result = self.claim_by_answering(
            first, second, self.make_show(seen), token="abc"
        )
        self.assertIs(result, False)
        self.assertEqual(seen, ["abc"])

    def test_move_to_occupied_folder_does_not_steal(self):
        vault1 = self.make_vault("vault1")
        vault2 = self.make_vault("vault2")
        owner = self.make_single(vault2)
        mover = self.make_single(vault1)
        self.assertIs(owner.claim(), True)
        self.assertIs(mover.claim(), True)
        seen = []
        outcome = {}

        def run():
            try:
                outcome["moved"] = mover.move(vault2)
            except BaseException as exc:
                outcome["error"] = exc

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10.0
        while thread.is_alive() and time.monotonic() < deadline:
            owner.answer(self.make_show(seen))
            time.sleep(0.01)
        thread.join(timeout=1.0)
        self.assertFalse(thread.is_alive())
        if "error" in outcome:
            raise outcome["error"]
        self.assertIs(outcome["moved"], False)
        self.assertEqual(seen, [""])
        self.assert_listener(mover)
        self.assert_listener(owner)
        old_new = self.make_single(vault1)
        self.assertIs(
            self.claim_by_answering(
                mover, old_new, self.make_show([]), token=""
            ),
            False,
        )
        third = self.make_single(vault2)
        seen2 = []
        result = self.claim_by_answering(
            owner, third, self.make_show(seen2), token="abc"
        )
        self.assertIs(result, False)
        self.assertEqual(seen2, ["abc"])


if __name__ == "__main__":
    unittest.main()
