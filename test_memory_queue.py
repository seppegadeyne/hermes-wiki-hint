"""Offline tests for memory_queue.py (stdlib only): synthetic Hermes homes in a temp dir."""

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.modules["hermes_cli"] = sys.modules["hermes_constants"] = None

import memory_queue as q
import memory_watch

NOW = 1_800_000_000
DAY = 86400


class Queue(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="memqueue ")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        os.makedirs(os.path.join(self.home, "memories"))
        self.memory("alpha one two", "beta three four")

    def memory(self, *entries):
        with open(os.path.join(self.home, "memories", "MEMORY.md"), "w", encoding="utf-8") as f:
            f.write("\n§\n".join(entries))

    def stage(self, pid, *ops, target="memory", days=1, origin="background_review"):
        folder = os.path.join(self.home, "pending", "memory")
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, pid + ".json"), "w", encoding="utf-8") as f:
            json.dump({"id": pid, "origin": origin, "created_at": NOW - days * DAY,
                       "payload": {"action": "batch", "target": target, "operations": list(ops)}}, f)

    def patch(self, entry="alpha one two", new="alpha 1"):
        return {"action": "patch", "matched_entry": entry, "old_text": entry[:5], "content": new}

    def test_applies_or_stale(self):
        self.stage("00000001", self.patch(), days=3)
        self.stage("00000002", self.patch("gone entry"), days=9)
        self.stage("00000003", {"action": "remove", "old_text": "beta"}, days=2)  # not pinned: unique fragment
        self.stage("00000004", {"action": "add", "content": "x"}, self.patch("gone entry"))
        rows = q.show(self.home, now=NOW)["proposals"]
        self.assertEqual([(r["id"], r["state"], r["days"]) for r in rows],
                         [("00000002", "stale", 9), ("00000001", "applies", 3),
                          ("00000003", "applies", 2), ("00000004", "stale", 1)])
        self.assertEqual(rows[2]["operations"][0]["entry"], "beta three four")
        self.assertEqual(len(q.show(self.home, limit=2, now=NOW)["proposals"]), 2)

    def test_malformed_records_are_left_alone(self):
        self.stage("00000001", self.patch())
        folder = os.path.join(self.home, "pending", "memory")
        for name, text in (("bad.json", "{}"), ("00000009.json", "nope"), ("0000000a.json", "[]"),
                           ("0000000b.json", '{"id": "0000000b", "payload": {"target": "memory", "operations": 3}}')):
            with open(os.path.join(folder, name), "w", encoding="utf-8") as f:
                f.write(text)
        self.assertEqual({r["id"] for r in q.show(self.home, now=NOW)["proposals"]}, {"00000001"})
        self.assertEqual(len(os.listdir(folder)), 5)

    def test_one_bad_record_does_not_block_the_others(self):
        self.stage("00000001", self.patch())
        self.stage("00000002", self.patch(new="half \ud800 emoji"))
        folder = os.path.join(self.home, "pending", "memory")
        good = {"origin": "background_review", "created_at": NOW,
                "payload": {"action": "batch", "target": "memory", "operations": [self.patch()]}}
        bad = {"00000003": dict(good, payload=dict(good["payload"], target=["memory"])),
               "00000004": dict(good, created_at=float("inf")), "00000005": dict(good, created_at=True)}
        for pid, record in bad.items():
            with open(os.path.join(folder, pid + ".json"), "w", encoding="utf-8") as f:
                json.dump(dict(record, id=pid), f)
        with open(os.path.join(folder, "00000006.json"), "w", encoding="utf-8") as f:
            f.write("[" * 200_000)
        shown = q.show(self.home, now=NOW)
        json.dumps(shown, ensure_ascii=False).encode("utf-8")
        self.assertEqual({r["id"] for r in shown["proposals"]}, {"00000001", "00000002"})
        self.assertEqual(shown["unreadable"], sorted([*bad, "00000006"]))
        self.assertFalse(q.close(self.home, "00000006", "outdated", "note")["ok"])  # its only copy stays
        self.assertTrue(q.close(self.home, "00000002", "outdated", "note")["ok"])
        with open(os.path.join(q._folder(self.home), "00000002.json"), encoding="utf-8") as f:
            self.assertEqual(json.load(f)["outcome"], "outdated")

    def test_writes_held_for_the_operator_are_left_alone(self):
        self.stage("00000001", {"action": "add", "content": "x"}, origin="foreground")
        self.stage("00000002", self.patch(), origin="assistant_tool")
        self.stage("00000003", {"action": "add", "content": "x"})  # an addition by the review is only here when held
        self.assertEqual(q.fingerprint(self.home), "")
        shown = q.show(self.home, now=NOW)
        self.assertEqual((shown["to_handle"], shown["held_for_operator"]), (0, 3))
        for n in (1, 2, 3):
            self.assertIn("only the operator", q.close(self.home, f"0000000{n}", "applied", "note")["error"])
        self.assertEqual(len(os.listdir(os.path.join(self.home, "pending", "memory"))), 3)

    def test_an_asked_proposal_waits_for_the_answer(self):
        self.stage("00000001", self.patch())
        asked = q.ask(self.home, "00000001", "keep it?", now=NOW)
        self.assertEqual(asked["operations"][0]["new"], "alpha 1")
        self.assertIn("wait for the answer", q.close(self.home, "00000001", "applied", "note")["error"])
        self.memory("beta three four")  # its entry is gone: nothing left to approve
        self.assertTrue(q.close(self.home, "00000001", "outdated", "note")["ok"])

    def test_an_edit_hermes_would_refuse_is_not_asked(self):
        self.stage("00000001", {"action": "remove", "old_text": "beta"})
        self.assertIn("refuses", q.ask(self.home, "00000001", "remove it?", now=NOW)["error"])

    def test_close_archives_with_the_outcome(self):
        self.stage("00000001", self.patch())
        self.assertTrue(q.close(self.home, "00000001", "saved", "fact is on page x")["ok"])
        self.assertEqual(q.show(self.home)["to_handle"], 0)
        with open(os.path.join(q._folder(self.home), "00000001.json"), encoding="utf-8") as f:
            done = json.load(f)
        self.assertEqual((done["outcome"], done["note"]), ("saved", "fact is on page x"))
        self.assertEqual(done["payload"]["operations"][0]["content"], "alpha 1")
        # approved or closed by somebody else meanwhile; a path is no id
        self.assertFalse(q.close(self.home, "00000001", "saved", "again")["ok"])
        self.assertFalse(q.close(self.home, "../../x", "saved", "note")["ok"])
        self.assertFalse(q.close(self.home, "00000001", "applied", " ")["ok"])

    def test_questions_are_capped_per_week(self):
        for n in range(5):
            self.stage(f"0000000{n}", self.patch())
        got = [q.ask(self.home, f"0000000{n}", "keep it?", now=NOW)["ok"] for n in range(5)]
        self.assertEqual(got, [True] * 3 + [False] * 2)
        shown = q.show(self.home, now=NOW)
        self.assertEqual((shown["to_handle"], shown["waiting_for_operator"]), (2, 3))
        self.assertTrue(q.ask(self.home, "00000003", "keep it?", now=NOW + 7 * DAY)["ok"])

    def test_still_true_questions_count_for_the_cap(self):
        memory_watch.snapshot(self.home, now=NOW - 70 * DAY)
        self.assertEqual(len(memory_watch.ask(self.home, now=NOW)), 2)
        for n in range(2):
            self.stage(f"0000000{n}", self.patch())
        self.assertTrue(q.ask(self.home, "00000000", "keep it?", now=NOW)["ok"])
        self.assertFalse(q.ask(self.home, "00000001", "keep it?", now=NOW)["ok"])

    def test_a_stale_proposal_is_not_asked(self):
        self.stage("00000001", self.patch("gone entry"))
        self.assertIn("cannot be approved", q.ask(self.home, "00000001", "keep it?", now=NOW)["error"])

    def test_no_answer_expires(self):
        self.stage("00000001", self.patch())
        self.stage("00000002", self.patch())
        for pid in ("00000001", "00000002"):
            q.ask(self.home, pid, "keep it?", now=NOW)
        os.unlink(q._pending_path(self.home, "00000002"))  # answered in Hermes
        self.assertEqual(q.expire(self.home, now=NOW + 29 * DAY), [])
        self.assertEqual(q.expire(self.home, now=NOW + 30 * DAY), ["00000001"])
        self.assertEqual(q.records(self.home), [])

    def test_fingerprint_changes_with_new_proposals_only(self):
        self.assertEqual(q.fingerprint(self.home), "")
        self.stage("00000001", self.patch())
        first = q.fingerprint(self.home)
        self.assertEqual(q.fingerprint(self.home), first)
        self.stage("00000002", self.patch())
        self.assertNotIn(q.fingerprint(self.home), ("", first))
        q.ask(self.home, "00000002", "keep it?", now=NOW)
        self.assertEqual(q.fingerprint(self.home), first)

    def test_memory_files_are_never_written(self):
        path = os.path.join(self.home, "memories", "MEMORY.md")
        with open(path, "rb") as f:
            before = f.read()
        self.stage("00000001", self.patch())
        q.show(self.home)
        q.ask(self.home, "00000001", "keep it?", now=NOW)
        q.expire(self.home, now=NOW + 40 * DAY)
        with open(path, "rb") as f:
            self.assertEqual(f.read(), before)


if __name__ == "__main__":
    unittest.main(verbosity=1)
