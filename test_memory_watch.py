"""Offline tests for memory_watch.py (stdlib only): synthetic Hermes homes in a temp dir."""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
# The test interpreter may be able to import a real Hermes: keep its .env and home out of the tests.
sys.modules["hermes_cli"] = sys.modules["hermes_constants"] = None
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import importlib.util

T0 = 1_700_000_000
DAY = 86400


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, file))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def mem_text(entries):
    return "\n§\n".join(entries) + "\n"


class Base(unittest.TestCase):
    def setUp(self):
        self.w = load("memory_watch_under_test", "memory_watch.py")
        self.tmp = tempfile.mkdtemp(prefix="memwatch ")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(self.home, "memories"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, name, text):
        with open(os.path.join(self.home, "memories", name), "w", encoding="utf-8") as f:
            f.write(text)

    def journal(self, records):
        path = os.path.join(self.home, "plugin-data", "wiki-hint", "memory-changes.jsonl")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            for rec in records:
                f.write((rec if isinstance(rec, str) else json.dumps(rec)) + "\n")

    def state_raw(self):
        with open(os.path.join(self.home, "plugin-data", "wiki-hint", "memory-watch.json"),
                  encoding="utf-8") as f:
            return f.read()

    def mem_bytes(self):
        out = {}
        for name in ("MEMORY.md", "USER.md"):
            path = os.path.join(self.home, "memories", name)
            if os.path.exists(path):
                with open(path, "rb") as f:
                    out[name] = f.read()
            else:
                out[name] = None
        return out


class LossGuard(Base):
    def test_loss_reported_with_previews(self):
        # distinct vocabularies: shared words would count as reword coverage
        entries = ["alpha bravo charlie about delta", "echo foxtrot golf hotel india",
                   "juliet kilo lima mike november", "oscar papa quebec romeo sierra"]
        self.write("MEMORY.md", mem_text(entries))
        self.w.snapshot(self.home, now=T0)
        self.write("MEMORY.md", mem_text(entries[:3]))
        report = self.w.losses(self.home)
        self.assertEqual(len(report), 1)
        self.assertEqual(report[0]["kind"], "entries")
        self.assertEqual(report[0]["count"], 1)
        self.assertEqual(report[0]["lost"], [" ".join(entries[3].split())[:60]])

    def test_reword_merge_and_split_not_reported(self):
        words_a = "alpha bravo charlie delta echo foxtrot golf hotel india"
        words_b = "juliet kilo lima mike november oscar papa quebec romeo"
        # reword: the same entry minus one word stays accounted for
        self.write("MEMORY.md", mem_text([words_a]))
        self.w.snapshot(self.home, now=T0)
        self.write("MEMORY.md", mem_text([words_a + " juliet"]))
        self.assertEqual(self.w.losses(self.home), [])
        # merge: one new entry carrying the words of two old ones
        self.write("MEMORY.md", mem_text([words_a, words_b]))
        self.w.snapshot(self.home, now=T0)
        self.write("MEMORY.md", mem_text([words_a + " " + words_b]))
        self.assertEqual(self.w.losses(self.home), [])
        # split: two new entries together covering the words of one old one
        self.write("MEMORY.md", mem_text([words_a]))
        self.w.snapshot(self.home, now=T0)
        halves = words_a.split()
        self.write("MEMORY.md", mem_text([" ".join(halves[:4]), " ".join(halves[4:])]))
        self.assertEqual(self.w.losses(self.home), [])

    def test_journalled_removal_not_reported_but_unjournalled_is(self):
        entries = ["one two three four five six seven eight", "nine ten eleven twelve thirteen fourteen"]
        self.write("MEMORY.md", mem_text(entries))
        self.w.snapshot(self.home, now=T0)
        self.write("MEMORY.md", mem_text(entries[:1]))
        rec = {"id": 1, "at": T0, "caller": "upkeep", "file": "MEMORY.md",
               "added": [], "replaced": [], "removed": [entries[1]], "reverts": False}
        self.journal([rec])
        self.assertEqual(self.w.losses(self.home), [])
        self.journal([])
        self.assertEqual(self.w.losses(self.home)[0]["kind"], "entries")

    def test_journal_replaced_old_counts(self):
        entries = ["alpha bravo charlie delta echo foxtrot", "golf hotel india juliet kilo lima"]
        self.write("MEMORY.md", mem_text(entries))
        self.w.snapshot(self.home, now=T0)
        self.write("MEMORY.md", mem_text([entries[0], "totally different words here now"]))
        rec = {"id": 2, "at": T0 + 1, "caller": "u", "file": "MEMORY.md", "added": [],
               "replaced": [{"old": entries[1], "new": "totally different words here now"}],
               "removed": [], "reverts": False}
        self.journal([rec])
        self.assertEqual(self.w.losses(self.home), [])

    def test_shrunk_long_entry(self):
        old_words = [f"word{i:02d}xxxxx" for i in range(20)]  # 20 words, 11 chars each -> >= 200 chars
        old = " ".join(old_words)
        self.write("MEMORY.md", mem_text([old]))
        self.w.snapshot(self.home, now=T0)
        # a new entry with 8 of the 20 words (0.4 coverage) and under half the chars
        self.write("MEMORY.md", mem_text([" ".join(old_words[:8])]))
        report = self.w.losses(self.home)
        self.assertEqual([r["kind"] for r in report], ["shrunk"])
        self.assertEqual(report[0]["count"], 1)

    def test_first_seen_kept_through_rewording(self):
        words = "alpha bravo charlie delta echo foxtrot golf hotel"
        self.write("MEMORY.md", mem_text([words]))
        self.w.snapshot(self.home, now=T0)
        self.write("MEMORY.md", mem_text([words + " india"]))
        self.w.snapshot(self.home, now=T0 + 10 * DAY)
        state = json.loads(self.state_raw())
        rec = state["files"]["MEMORY.md"]["entries"][0]
        self.assertEqual(rec["first_seen"], T0)


class Secrets(Base):
    def test_secret_entry_has_no_readable_text_in_state(self):
        self.write("MEMORY.md", mem_text(["password: Tr0ub4dorAnd3", "plain entry stays readable"]))
        self.w.snapshot(self.home, now=T0)
        raw = self.state_raw()
        self.assertNotIn("Tr0ub4dor", raw)
        self.assertNotIn("password", raw)
        self.assertIn("plain entry stays readable", raw)
        self.write("MEMORY.md", mem_text(["plain entry stays readable"]))
        report = self.w.losses(self.home)
        self.assertEqual(report[0]["lost"], [self.w.HIDDEN])

    def test_ordinary_words_are_no_secret(self):
        self.assertFalse(self.w.looks_secret("task-list on disk-cache, desk-lamp"))

    def test_more_providers_and_sentences(self):
        for text in ("ghs_abc", "xapp-1-abc", "ASIAABCDEFGH", "gsk_abcdefgh12", "hf_abcdefgh12", "npm_abcdefgh12",
                     "eyJhbGciOi.eyJzdWIi", "password for the router is hunter2", "Wachtwoord van de wifi is geheim1"):
            self.assertTrue(self.w.looks_secret(text), text)
        for text in ("hf_home is a folder", "npm_config lives elsewhere", "Prefers short answers; token counts are fine"):
            self.assertFalse(self.w.looks_secret(text), text)

    def test_other_ways_to_write_a_secret(self):
        for text in ("wachtwoord: abc123", "passwoord=abc123", "password is hunter2", "token abcd1234efgh",
                     "api-key: abc123", "glpat-abc123", "postgres://user:hunter2@db/x"):
            self.assertTrue(self.w.looks_secret(text), text)
        self.assertFalse(self.w.looks_secret("Uses token counting; see https://example.org/a@b"))

    def test_looks_secret(self):
        w = self.w
        self.assertTrue(w.looks_secret("-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----"))
        for prefix in ("sk-", "ghp_", "gho_", "github_pat_", "xoxb-", "xoxp-", "AKIA", "AIza"):
            self.assertTrue(w.looks_secret(prefix + "anything"), prefix)
        self.assertTrue(w.looks_secret("token = abcdef123456"))
        self.assertTrue(w.looks_secret("api_key: abcdef"))
        self.assertTrue(w.looks_secret("run " + "a1" * 16 + " now"))  # 32-char run, letters + digits
        self.assertFalse(w.looks_secret("the path /srv/data/" + "a" * 40 + " is fine"))  # slash: not a secret
        self.assertFalse(w.looks_secret("short run a1b2c3"))
        self.assertFalse(w.looks_secret("token = ab"))  # value under 6 chars


class Questions(Base):
    def setUp(self):
        super().setUp()
        self.entries = [f"old entry {i} about subject {i} with more words {i}" for i in range(5)]
        self.write("MEMORY.md", mem_text(self.entries))
        self.w.snapshot(self.home, now=T0 - 70 * DAY)  # first_seen is 70 days before T0

    def test_ask_limit_and_order(self):
        asked = self.w.ask(self.home, now=T0, limit=2)
        self.assertEqual(len({a["id"] for a in asked}), 2)
        self.assertEqual([a["file"] for a in asked], ["MEMORY.md", "MEMORY.md"])
        self.assertEqual(asked[0]["preview"], " ".join(self.entries[0].split())[:60])

    def test_second_start_of_the_report_repeats_the_same_questions(self):
        first = self.w.ask(self.home, now=T0)
        self.assertEqual(self.w.ask(self.home, now=T0 + 60), first)

    def test_ask_cooldown_while_unanswered(self):
        self.w.ask(self.home, now=T0, limit=5)
        self.assertEqual(self.w.ask(self.home, now=T0 + DAY), [])  # all asked, no answer yet
        again = self.w.ask(self.home, now=T0 + 15 * DAY)
        self.assertEqual(len(again), 3)  # limit default, cooldown over

    def test_ask_keep_rest_90_days(self):
        asked = self.w.ask(self.home, now=T0, limit=5)
        for a in asked:
            self.w.answer(self.home, a["id"], "keep", now=T0)
        self.assertEqual(self.w.ask(self.home, now=T0 + 20 * DAY), [])  # all resting on a keep
        self.assertEqual(len(self.w.ask(self.home, now=T0 + 91 * DAY)), 3)  # rest over

    def test_secret_never_asked(self):
        self.write("MEMORY.md", mem_text(["password: Tr0ub4dorAnd3"] + self.entries))
        self.w.snapshot(self.home, now=T0 - 70 * DAY)
        asked = self.w.ask(self.home, now=T0, limit=5)
        self.assertNotIn("(hidden", json.dumps(asked))
        self.assertNotIn("password", json.dumps(asked))

    def test_answer_keep_drop_unknown_and_changed(self):
        asked = self.w.ask(self.home, now=T0)
        result = self.w.answer(self.home, asked[0]["id"], "keep", now=T0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["file"], "MEMORY.md")
        for unknown in (99, "1", "deadbeef", "../x"):
            self.assertTrue(self.w.answer(self.home, unknown, "keep")["unknown"])
        # the entry changed since it was asked -> fp gone -> error
        self.write("MEMORY.md", mem_text(self.entries[1:]))
        self.assertFalse(self.w.answer(self.home, asked[0]["id"], "drop")["ok"])

    def test_pending_drops(self):
        self.w.answer(self.home, self.w.ask(self.home, now=T0)[0]["id"], "drop", now=T0)
        drops = self.w.pending_drops(self.home)
        self.assertEqual(len(drops), 1)
        self.assertEqual(drops[0]["file"], "MEMORY.md")
        self.assertEqual(drops[0]["text"], self.entries[0])
        # once the entry is gone from the file it is no longer pending
        self.write("MEMORY.md", mem_text(self.entries[1:]))
        self.assertEqual(self.w.pending_drops(self.home), [])

    def test_snapshot_drops_questions_of_gone_entries(self):
        self.w.ask(self.home, now=T0)
        self.write("MEMORY.md", mem_text([]))
        self.w.snapshot(self.home, now=T0 + DAY)
        state = json.loads(self.state_raw())
        self.assertEqual(state["questions"], {})


class Robustness(Base):
    def test_corrupt_state_and_journal_are_tolerated(self):
        os.makedirs(os.path.join(self.home, "plugin-data", "wiki-hint"))
        with open(os.path.join(self.home, "plugin-data", "wiki-hint", "memory-watch.json"),
                  "w", encoding="utf-8") as f:
            f.write("not json {{{")
        self.assertEqual(self.w.losses(self.home), [])
        self.write("MEMORY.md", mem_text(["some entry here now"]))
        self.w.snapshot(self.home, now=T0)  # rebuilds the state over the corrupt file
        self.journal(["{broken", "[1, 2]", json.dumps({"at": T0, "removed": ["some entry here now"]})])
        self.write("MEMORY.md", mem_text([]))
        self.assertEqual(self.w.losses(self.home), [])  # journal line still honoured

    def test_state_with_wrong_types_is_ignored(self):
        self.write("MEMORY.md", mem_text(["alpha beta gamma"]))
        self.w.snapshot(self.home, now=T0)
        good = json.loads(self.state_raw())
        for field, value in (("words", 3), ("words", [None]), ("chars", "x"), ("fp", None), ("first_seen", "y")):
            bad = json.loads(json.dumps(good))
            bad["files"]["MEMORY.md"]["entries"][0][field] = value
            with open(self.w._state_path(self.home), "w", encoding="utf-8") as f:
                json.dump(bad, f)
            self.assertEqual(self.w.losses(self.home), [])
            self.w.ask(self.home, now=T0)
            self.w.snapshot(self.home, now=T0)

    def test_entries_without_latin_words_are_watched_too(self):
        self.write("MEMORY.md", mem_text(["\u5fd8\u308c\u306a\u3044", "\u732b\u304c\u597d\u304d"]))
        self.w.snapshot(self.home, now=T0)
        self.write("MEMORY.md", "")
        self.assertEqual(self.w.losses(self.home)[0]["count"], 2)

    def test_no_snapshot_means_no_losses(self):
        self.write("MEMORY.md", mem_text(["an entry"]))
        self.assertEqual(self.w.losses(self.home), [])

    def test_memory_files_never_written(self):
        self.write("MEMORY.md", mem_text(["first entry about things", "second entry about things"]))
        self.write("USER.md", mem_text(["user fact here"]))
        before = self.mem_bytes()
        self.w.snapshot(self.home, now=T0 - 70 * DAY)
        self.w.snapshot(self.home, now=T0)
        self.w.losses(self.home)
        asked = self.w.ask(self.home, now=T0)
        self.w.answer(self.home, asked[0]["id"], "keep", now=T0)
        self.w.answer(self.home, asked[0]["id"], "drop", now=T0 + DAY)
        self.w.pending_drops(self.home)
        self.assertEqual(self.mem_bytes(), before)

    def test_main_usage_and_snapshot_silence(self):
        self.write("MEMORY.md", mem_text(["an entry about things"]))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.w.main(["snapshot", "--home", self.home]), 0)
        self.assertEqual(out.getvalue(), "")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.w.main(["losses"]), 2)
            self.assertEqual(self.w.main(["bogus", "--home", self.home]), 2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.w.main(["losses", "--home", self.home])
        self.assertEqual(json.loads(out.getvalue()), [])


if __name__ == "__main__":
    unittest.main()