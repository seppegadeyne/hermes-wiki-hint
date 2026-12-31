"""Tests for the memory change-set contract (stdlib, offline, temp homes)."""

import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import memory_edit as m

WRITER = """
import sys
sys.path.insert(0, sys.argv[1])
import memory_edit as m
for i in range(20):
    result = m.apply_change_set(sys.argv[2], {"contract_version": 1, "caller": "t", "file": sys.argv[4],
                                             "add": [sys.argv[3] + str(i)], "limit": 10000})
    assert result["status"] == "applied" and result["change_id"], result
"""
CLI = "import sys; sys.path.insert(0, sys.argv[1]); import memory_edit as m; sys.exit(m.contract_main(sys.argv[3:], sys.argv[2]))"


class Contract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        os.mkdir(os.path.join(self.home, "memories"))
        self.path = os.path.join(self.home, "memories", "MEMORY.md")
        self.write("alpha", "beta")

    def write(self, *entries):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(m.ENTRY_DELIMITER.join(entries))

    def entries(self):
        return m.read_entries(self.path)

    def change(self, limit=1000, **operations):
        return m.apply_change_set(self.home, {"contract_version": 1, "caller": "test:L-1", "file": "MEMORY.md",
                                             "limit": limit, **operations})

    def revert(self, change_id):
        return m.revert_change(self.home, change_id, "operator")

    def test_apply_and_revert_roundtrip(self):
        result = self.change(add=["gamma"], replace=[{"old": "alpha", "new": "ALPHA"}], remove=["beta"])
        self.assertEqual((result["status"], result["entries"]), ("applied", 2))
        self.assertTrue(os.path.exists(result["backup"]))
        self.assertEqual(self.entries(), ["ALPHA", "gamma"])
        record = m.read_journal(self.home)[0]
        self.assertEqual((record["id"], record["caller"], record["added"], record["removed"]),
                         (result["change_id"], "test:L-1", ["gamma"], ["beta"]))
        self.assertRegex(record["id"], "^[0-9a-f]{12}$")
        journal = m.journal_path(self.home)
        self.assertEqual(stat.S_IMODE(os.stat(journal).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(journal)).st_mode), 0o700)
        undone = self.revert(result["change_id"])
        self.assertEqual(undone["status"], "applied")
        self.assertEqual(self.entries(), ["alpha", "beta"])
        self.assertEqual(m.read_journal(self.home)[1]["reverts"], result["change_id"])

    def test_revert_keeps_entries_added_meanwhile(self):
        first = self.change(add=["gamma"])
        self.change(add=["delta"])
        self.assertEqual(self.revert(first["change_id"])["status"], "applied")
        self.assertEqual(self.entries(), ["alpha", "beta", "delta"])

    def test_conflicts_write_nothing(self):
        first = self.change(add=["gamma"], remove=["beta"])
        self.write("alpha", "gamma edited", "beta")
        result = self.revert(first["change_id"])
        self.assertEqual((result["status"], len(result["conflicts"])), ("conflict", 2))
        self.assertEqual(self.entries(), ["alpha", "gamma edited", "beta"])
        self.assertEqual(self.change(remove=["missing"])["status"], "conflict")
        self.assertEqual(self.change(replace=[{"old": "missing", "new": "x"}])["status"], "conflict")
        self.assertEqual(self.change(remove=self.entries())["status"], "conflict")

    def test_double_revert_conflicts(self):
        first = self.change(add=["gamma"])
        self.revert(first["change_id"])
        self.write("alpha", "beta", "gamma")
        self.assertEqual(self.revert(first["change_id"])["status"], "conflict")
        self.assertEqual(self.entries(), ["alpha", "beta", "gamma"])

    def test_replace_into_an_existing_entry(self):
        result = self.change(replace=[{"old": "alpha", "new": "beta"}], add=["beta"])
        record = m.read_journal(self.home)[0]
        self.assertEqual((record["added"], record["replaced"], record["removed"]), ([], [], ["alpha"]))
        self.assertEqual(self.revert(result["change_id"])["status"], "applied")
        self.assertEqual(self.entries(), ["beta", "alpha"])

    def test_the_configured_limit_wins_over_a_higher_one(self):
        with open(os.path.join(self.home, "config.yaml"), "w", encoding="utf-8") as f:
            f.write("memory:\n  memory_char_limit: 60\n")
        self.assertEqual(self.change(add=["x" * 70], limit=10_000)["status"], "over_limit")

    def test_backups_are_never_overwritten_in_place(self):
        first = self.change(add=["n0"])["backup"]
        with open(first, encoding="utf-8") as f:
            original = f.read()
        paths = [self.change(add=[f"n{i}"])["backup"] for i in range(1, 8)]
        self.assertEqual(len({first, *paths}), 8)
        with open(first, encoding="utf-8") as f:
            self.assertEqual(f.read(), original)
        self.assertTrue(all(os.path.exists(p) for p in paths[-4:]))
        self.assertFalse(os.path.exists(paths[0]))

    def test_a_symlinked_memory_file_stays_a_symlink(self):
        real = os.path.join(self.home, "real.md")
        os.replace(self.path, real)
        os.symlink(real, self.path)
        self.assertEqual(self.change(add=["via link"])["status"], "applied")
        self.assertTrue(os.path.islink(self.path))
        with open(real, encoding="utf-8") as f:
            self.assertIn("via link", f.read())

    def test_a_crlf_delimiter_is_refused(self):
        for text in ("a\r\n§\r\nb", "a\r§\rb"):
            self.assertEqual(self.change(add=[text])["status"], "invalid")

    def test_purge_deletes_old_history_only(self):
        backup = self.change(add=["n1"])["backup"]
        folder = os.path.join(self.home, "plugin-data", "wiki-hint", "memory-queue")
        os.makedirs(folder)
        for name in ("0123abcd.json", "asked.json"):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write("{}")
        self.assertEqual(m.purge(self.home, 1)["deleted"], {"journal": 0, "backups": 0, "proposals": 0})
        self.assertEqual(m.purge(self.home, -1)["deleted"], {"journal": 1, "backups": 1, "proposals": 1})
        self.assertFalse(os.path.exists(backup))
        self.assertEqual(os.listdir(folder), ["asked.json"])
        self.assertEqual(m.read_journal(self.home), [])

    def test_unchanged_and_over_limit_write_nothing(self):
        self.assertEqual(self.change(add=["alpha"])["status"], "unchanged")
        self.assertEqual(self.change(add=["x" * 50], limit=20)["status"], "over_limit")
        self.assertEqual(self.entries(), ["alpha", "beta"])
        self.assertEqual(sorted(os.listdir(self.home)), ["memories"])

    def test_invalid_change_sets_touch_nothing(self):
        good = {"contract_version": 1, "caller": "t", "file": "MEMORY.md", "add": ["x"], "limit": 100}
        bad = [[], {**good, "extra": 1}, {**good, 1: 1}, {**good, "contract_version": 2},
               {**good, "contract_version": True}, {**good, "contract_version": 1.0},
               {**good, "limit": True}, {**good, "limit": 0}, {**good, "limit": "9"},
               {**good, "caller": ""}, {**good, "caller": "-x"}, {**good, "caller": "a b"},
               {**good, "caller": "a\n"}, {**good, "caller": "a" * 81}, {**good, "caller": 1},
               {**good, "file": "memory.md"}, {**good, "file": "../MEMORY.md"}, {**good, "file": []},
               {**good, "add": []}, {**good, "add": "x"}, {**good, "add": None}, {**good, "add": [" "]},
               {**good, "add": [1]}, {**good, "add": ["\ud800"]}, {**good, "add": ["a\n§\nb"]},
               {**good, "remove": [""]}, {**good, "replace": ["x"]}, {**good, "replace": [{"old": "alpha"}]},
               {**good, "replace": [{"old": "alpha", "new": " "}]},
               {**good, "replace": [{"old": "alpha", "new": "b", "z": 1}]}]
        bad += [{k: v for k, v in good.items() if k != key} for key in ("contract_version", "caller", "file", "limit")]
        for change_set in bad:
            with self.subTest(change_set=change_set):
                self.assertEqual(m.apply_change_set(self.home, change_set)["status"], "invalid")
        self.assertEqual(sorted(os.listdir(os.path.join(self.home, "memories"))), ["MEMORY.md", "MEMORY.md.lock"])
        self.assertEqual(self.entries(), ["alpha", "beta"])
        self.assertEqual(self.revert("000000000000")["status"], "invalid")
        self.assertEqual(m.revert_change(self.home, "x", "bad caller")["status"], "invalid")

    def cli(self, *args, stdin=b""):
        done = subprocess.run([sys.executable, "-c", CLI, HERE, self.home, *args], input=stdin,
                              capture_output=True, check=False)
        self.assertEqual(done.stderr, b"")
        return done.returncode, json.loads(done.stdout)

    def test_command_line_stdin_and_exit_codes(self):
        change = {"contract_version": 1, "caller": "t", "file": "MEMORY.md", "add": ["é 🙂"], "limit": 100}
        code, result = self.cli("apply", "-", "--json", stdin=json.dumps(change).encode())
        self.assertEqual((code, result["status"]), (0, "applied"))
        code, shown = self.cli("show", "--file", "MEMORY.md")
        self.assertEqual((code, shown["files"]["MEMORY.md"]["entries"][2]["text"]), (0, "é 🙂"))
        self.assertEqual(list(self.cli("show")[1]["files"]), ["MEMORY.md", "USER.md"])
        self.assertEqual(self.cli("revert", result["change_id"], "--caller", "t:2")[0], 0)
        self.assertEqual(self.cli("revert", result["change_id"])[0], 3)
        self.assertEqual(self.cli("apply", "-", stdin=json.dumps({**change, "limit": 1}).encode())[0], 4)
        self.assertEqual(self.cli("apply", "-", stdin=b"{nope")[0], 2)
        self.assertEqual(self.cli("apply", "-", stdin=b"\xff")[0], 1)
        self.assertEqual(self.cli("apply", os.path.join(self.home, "absent.json"))[0], 1)
        self.assertEqual(self.cli("frobnicate")[0], 2)
        self.assertEqual(self.cli()[0], 2)
        self.assertEqual(self.cli("--contract"), (0, {"contract_version": 1}))
        with open(self.path, "wb") as f:
            f.write(b"\xff")
        for args, stdin in ((("show",), b""), (("apply", "-"), json.dumps(change).encode())):
            code, result = self.cli(*args, stdin=stdin)
            self.assertEqual((code, result["status"]), (1, "error"))

    def test_corrupt_journal_lines_are_skipped(self):
        first = self.change(add=["gamma\u2028delta"])
        with open(m.journal_path(self.home), "ab") as f:
            f.write(b'\xff{broken\n[1]\n{"id": "x"}\n{"torn')
        self.change(add=["more"])
        self.assertEqual(len(m.read_journal(self.home)), 2)
        self.assertEqual(self.revert(first["change_id"])["status"], "applied")

    def test_journal_is_capped(self):
        first = self.change(add=["n0"])["change_id"]
        for i in range(1, m.KEEP_CHANGES + 1):
            self.change(add=[f"n{i}"], limit=10000)
        records = m.read_journal(self.home)
        self.assertEqual((len(records), records[-1]["added"]), (200, ["n200"]))
        self.assertEqual(self.revert(first)["status"], "invalid")

    def test_unwritable_journal_is_reported_not_raised(self):
        with mock.patch.object(m, "_journal", side_effect=OSError("disk full")):
            result = self.change(add=["gamma"])
        self.assertEqual((result["status"], result["change_id"], result["journal_error"]),
                         ("applied", None, "disk full"))
        self.assertIn("gamma", self.entries())

    def test_path_based_apply_journals_only_under_memories(self):
        result = m.apply(self.path, {"add": ["gamma"], "limit": 100})
        record = m.read_journal(self.home)[0]
        self.assertEqual((record["id"], record["caller"]), (result["change_id"], "memory_edit"))
        m.restore(self.path, result["backup"])
        self.assertEqual(len(m.read_journal(self.home)), 1)
        other = os.path.join(self.home, "MEMORY.md")
        self.assertNotIn("change_id", m.apply(other, {"add": ["x"], "limit": 100}))
        plan = os.path.join(self.home, "plan.json")
        with open(plan, "w", encoding="utf-8") as f:
            json.dump({"remove": ["nothing"], "limit": 100}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(m.main(["apply", self.path, plan]), 1)
        self.assertEqual(len(m.read_journal(self.home)), 1)

    def test_two_processes_lose_nothing(self):
        for run, names in enumerate((("MEMORY.md", "MEMORY.md"), ("MEMORY.md", "USER.md"))):
            writers = [subprocess.Popen([sys.executable, "-c", WRITER, HERE, self.home, f"{run}-{n}-", name])
                       for n, name in enumerate(names)]
            self.assertEqual([w.wait(timeout=60) for w in writers], [0, 0])
        self.assertEqual(len(self.entries()), 2 + 60)
        self.assertEqual(len(m.read_journal(self.home)), 80)


if __name__ == "__main__":
    unittest.main()
