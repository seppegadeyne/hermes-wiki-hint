"""Tests for wiki_lock.py: python3 test_wiki_lock.py (stdlib, offline, temp dirs)."""

import json
import multiprocessing
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import wiki_lock

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "wiki_lock.py")


def _racer(vault, holder, start, results):
    start.wait()
    results.put((holder, wiki_lock.acquire(vault, holder, 60)["acquired"]))


def _appender(vault, holder, out, start):
    start.wait()
    if not wiki_lock.acquire(vault, holder, 60, wait=30)["acquired"]:
        sys.exit(1)
    for part in ("begin", "end"):
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"{holder} {part}\n")
        time.sleep(0.02)
    if not wiki_lock.release(vault, holder)["released"]:
        sys.exit(1)


class LockTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.vault = tmp.name
        self.lock = os.path.join(self.vault, wiki_lock.LOCK_NAME)

    def put(self, text, age=0):
        with open(self.lock, "w", encoding="utf-8") as f:
            f.write(text)
        stamp = time.time() - age
        os.utime(self.lock, (stamp, stamp))

    def put_expired(self):
        self.put(json.dumps({"holder": "old", "pid": 1, "acquired_at": 1.0, "expires_at": 2.0}))

    def test_acquire_renew_refuse_release(self):
        first = wiki_lock.acquire(self.vault, "a", 30)
        self.assertTrue(first["acquired"])
        self.assertEqual(os.stat(self.lock).st_mode & 0o777, 0o600)
        renewed = wiki_lock.acquire(self.vault, "a", 90)
        self.assertTrue(renewed["acquired"])
        self.assertGreater(renewed["expires_at"], first["expires_at"])
        other = wiki_lock.acquire(self.vault, "b", 30)
        self.assertEqual(other, {"acquired": False, "holder": "a", "expires_at": renewed["expires_at"]})
        self.assertEqual(wiki_lock.release(self.vault, "b"), {"released": False})
        self.assertEqual(wiki_lock.status(self.vault)["holder"], "a")
        self.assertEqual(wiki_lock.release(self.vault, "a"), {"released": True})
        self.assertEqual(wiki_lock.release(self.vault, "a"), {"released": False})
        self.assertIsNone(wiki_lock.status(self.vault))

    def test_wait(self):
        wiki_lock.acquire(self.vault, "a", 30)
        began = time.monotonic()
        self.assertFalse(wiki_lock.acquire(self.vault, "b", 30, wait=0.6)["acquired"])
        self.assertGreaterEqual(time.monotonic() - began, 0.6)
        timer = threading.Timer(0.2, wiki_lock.release, (self.vault, "a"))
        timer.start()
        self.addCleanup(timer.join)
        self.assertTrue(wiki_lock.acquire(self.vault, "b", 30, wait=5)["acquired"])

    def test_expired_takeover(self):
        self.put_expired()
        self.assertIsNone(wiki_lock.status(self.vault))
        self.assertEqual(wiki_lock.release(self.vault, "old"), {"released": False})
        self.assertTrue(os.path.exists(self.lock))
        self.assertTrue(wiki_lock.acquire(self.vault, "new", 30)["acquired"])

    def test_corrupt_lease(self):
        bad = ["", "{", "[]", "[" * 3000, "x" * 5000, '{"holder": "a"}',
               '{"holder": "a", "pid": 1, "acquired_at": 1, "expires_at": NaN}',
               '{"holder": "a", "pid": 1, "acquired_at": 1, "expires_at": "9"}',
               '{"holder": "a b", "pid": 1, "acquired_at": 1, "expires_at": 9e12}']
        for text in bad:
            with self.subTest(text=text[:70]):
                self.put(text)
                self.assertIsNone(wiki_lock.status(self.vault))
                self.assertEqual(wiki_lock.acquire(self.vault, "unknown", 30)["acquired"], False)
                self.assertEqual(wiki_lock.release(self.vault, "unknown"), {"released": False})
                self.put(text, age=120)
                self.assertTrue(wiki_lock.acquire(self.vault, "b", 30)["acquired"])

    def test_a_lease_beyond_the_maximum_is_corrupt(self):
        self.put(json.dumps({"holder": "x", "pid": 1, "acquired_at": 1.0, "expires_at": 1e18}), age=120)
        self.assertTrue(wiki_lock.acquire(self.vault, "a", 30)["acquired"])

    def test_a_held_guard_does_not_block_for_ever(self):
        with wiki_lock._guard(self.vault):
            began = time.monotonic()
            self.assertEqual(wiki_lock.acquire(self.vault, "a", 30, wait=1),
                             {"acquired": False, "holder": "unknown", "expires_at": None})
            self.assertLess(time.monotonic() - began, 3)
        wiki_lock.probe(self.vault)

    def test_a_fifo_as_lease_does_not_hang(self):
        os.mkfifo(self.lock)
        done = subprocess.run([sys.executable, SCRIPT, "status", "--vault", self.vault], capture_output=True, timeout=10)
        self.assertEqual(done.returncode, 0)

    def test_symlinked_guard_refused(self):
        target = os.path.join(self.vault, "target")
        os.symlink(target, os.path.join(self.vault, wiki_lock.GUARD_NAME))
        with self.assertRaises(OSError):
            wiki_lock.acquire(self.vault, "a", 30)
        self.assertFalse(os.path.exists(target))
        self.assertFalse(os.path.exists(self.lock))

    def test_without_fcntl(self):
        with mock.patch.object(wiki_lock, "fcntl", None):
            self.assertTrue(wiki_lock.acquire(self.vault, "a", 30)["acquired"])
            self.assertFalse(wiki_lock.acquire(self.vault, "b", 30)["acquired"])
            self.assertTrue(wiki_lock.release(self.vault, "a")["released"])
        self.assertEqual(os.listdir(self.vault), [])

    def test_invalid_values(self):
        cases = [("a", 0, 0), ("a", 86401, 0), ("a", float("nan"), 0), ("a", 5, -1), ("a", 5, 601),
                 ("", 5, 0), ("-a", 5, 0), ("a\n", 5, 0), ("a" * 81, 5, 0)]
        for holder, ttl, wait in cases:
            with self.subTest(holder=holder, ttl=ttl, wait=wait), self.assertRaises(ValueError):
                wiki_lock.acquire(self.vault, holder, ttl, wait)
        with self.assertRaises(ValueError):
            wiki_lock.acquire(os.path.join(self.vault, "missing"), "a", 5)

    def test_cli(self):
        def run(*args):
            done = subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, timeout=30)
            self.assertEqual(done.stderr, "")
            return done.returncode, json.loads(done.stdout)

        vault = ("--vault", self.vault)
        self.assertEqual(run("status", *vault), (0, {"lease": None}))
        self.assertEqual(run("acquire", *vault, "--holder", "a", "--ttl", "30")[0], 0)
        code, out = run("acquire", *vault, "--holder", "b", "--ttl", "30")
        self.assertEqual((code, out["holder"]), (1, "a"))
        self.assertEqual(run("status", *vault)[1]["lease"]["holder"], "a")
        self.assertEqual(run("release", *vault, "--holder", "b"), (1, {"released": False}))
        self.assertEqual(run("release", *vault, "--holder", "a"), (0, {"released": True}))
        for args in ((), ("nope",), ("--help",), ("status",), ("status", "--vault", SCRIPT),
                     ("acquire", *vault, "--holder", "a"),
                     ("acquire", *vault, "--holder", "a", "--ttl", "abc"),
                     ("acquire", *vault, "--holder", "a", "--ttl", "inf")):
            with self.subTest(args=args):
                code, out = run(*args)
                self.assertEqual(code, 2)
                self.assertIn("error", out)

    def start(self, target, args_list):
        procs = [multiprocessing.Process(target=target, args=args) for args in args_list]
        for proc in procs:
            proc.start()
            self.addCleanup(proc.kill)
        return procs

    def join(self, procs):
        for proc in procs:
            proc.join(30)
            self.assertEqual(proc.exitcode, 0)

    def test_race_for_expired_lease_has_one_winner(self):
        for round_ in range(20):
            self.put_expired()
            start, results = multiprocessing.Barrier(8), multiprocessing.Queue()
            procs = self.start(_racer, [(self.vault, f"p{i}", start, results) for i in range(8)])
            got = [results.get(timeout=30) for _ in procs]
            self.join(procs)
            winners = [holder for holder, won in got if won]
            self.assertEqual(len(winners), 1, f"round {round_}: {winners}")
            self.assertEqual(wiki_lock.status(self.vault)["holder"], winners[0])

    def test_holders_never_interleave(self):
        out = os.path.join(self.vault, "out.txt")
        start = multiprocessing.Barrier(5)
        self.join(self.start(_appender, [(self.vault, f"p{i}", out, start) for i in range(5)]))
        with open(out, encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(len(lines), 10)
        for begin, end in zip(lines[::2], lines[1::2]):
            self.assertEqual(begin.replace("begin", "end"), end)


if __name__ == "__main__":
    unittest.main()
