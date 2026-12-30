"""tracker.py 테스트. 실행: python3 -m unittest test_tracker.py (skills/english 에서)"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).parent
SCRIPT = HERE / "tracker.py"


class TrackerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "p.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_cmd(self, day, *args, stdin=None):
        env = dict(os.environ, ENGLISH_STUDY_FILE=str(self.file), ENGLISH_STUDY_TODAY=day)
        r = subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin,
                           capture_output=True, text=True, env=env)
        return r

    def ok(self, day, *args, stdin=None):
        r = self.run_cmd(day, *args, stdin=stdin)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def finish(self, day, payload):
        return self.ok(day, "finish", json.dumps(payload))

    # ---------- 정상 ----------
    def test_first_start(self):
        s = self.ok("2026-12-04", "start")
        self.assertTrue(s["first_time"])
        self.assertEqual(s["streak_if_finished"], 1)
        self.assertEqual(s["level"]["name"], "Lv.1 Hello")
        self.assertEqual(s["review"], [])

    def test_streak_consecutive_days(self):
        self.finish("2026-12-04", {"xp": 50})
        out = self.finish("2026-12-05", {"xp": 50})
        self.assertEqual(out["streak"], 2)
        self.assertEqual(out["xp"], 100)
        self.assertTrue(out["level_up"])
        self.assertEqual(out["level"]["name"], "Lv.2 Small Talk")

    def test_new_item_due_tomorrow_and_box_progress(self):
        self.finish("2026-12-04", {"new_items": [{"ko": "포장해 주세요", "en": "Can I get it to go?"}]})
        self.assertEqual(self.ok("2026-12-04", "start")["review"], [])
        rv = self.ok("2026-12-05", "start")["review"]
        self.assertEqual([r["en"] for r in rv], ["Can I get it to go?"])
        # 맞히면 box 2 → 2일 뒤
        self.finish("2026-12-05", {"reviewed": [{"en": "can i get it to go? ", "ok": True}]})
        self.assertEqual(self.ok("2026-12-06", "start")["review"], [])
        self.assertEqual(self.ok("2026-12-07", "start")["review"][0]["box"], 2)

    def test_profile(self):
        self.ok("2026-12-04", "profile", '{"interests": ["여행", "회사"]}')
        self.assertEqual(self.ok("2026-12-04", "start")["interests"], ["여행", "회사"])

    def test_finish_from_stdin(self):
        out = self.ok("2026-12-04", "finish", stdin='{"xp": 10, "situation": "it\'s café"}')
        self.assertEqual(out["xp"], 10)

    # ---------- 실패 ----------
    def test_wrong_answer_resets_box(self):
        self.finish("2026-12-01", {"new_items": [{"ko": "a", "en": "A b"}]})
        self.finish("2026-12-02", {"reviewed": [{"en": "A b", "ok": True}]})   # box 2
        self.finish("2026-12-04", {"reviewed": [{"en": "A b", "ok": False}]})  # box 1
        rv = self.ok("2026-12-05", "start")["review"]
        self.assertEqual(rv[0]["box"], 1)

    def test_broken_streak_restarts(self):
        self.finish("2026-12-01", {})
        self.finish("2026-12-02", {})
        out = self.finish("2026-12-05", {})
        self.assertEqual(out["streak"], 1)
        self.assertEqual(out["best_streak"], 2)

    def test_bad_json_and_bad_command(self):
        self.assertEqual(self.run_cmd("2026-12-04", "finish", "{oops").returncode, 1)
        self.assertEqual(self.run_cmd("2026-12-04", "nope").returncode, 2)
        self.assertFalse(self.file.exists())

    def test_unknown_review_and_negative_xp_ignored(self):
        out = self.finish("2026-12-04", {"xp": -50, "reviewed": [{"en": "없는 문장", "ok": True}]})
        self.assertEqual(out["xp"], 0)

    # ---------- 경계값 ----------
    def test_same_day_twice_keeps_streak_and_days(self):
        self.finish("2026-12-04", {})
        s = self.ok("2026-12-04", "start")
        self.assertTrue(s["already_done_today"])
        self.assertEqual(s["streak_if_finished"], 1)
        out = self.finish("2026-12-04", {})
        self.assertEqual((out["streak"], out["days"]), (1, 1))

    def test_month_and_year_boundary(self):
        self.finish("2026-12-31", {})
        self.assertEqual(self.finish("2027-01-01", {})["streak"], 2)

    def test_review_capped_at_three_oldest_first(self):
        for i, d in enumerate(["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]):
            self.finish(d, {"new_items": [{"ko": str(i), "en": f"S{i}"}]})
        rv = self.ok("2026-12-10", "start")["review"]
        self.assertEqual([r["en"] for r in rv], ["S0", "S1", "S2"])

    def test_duplicate_new_item_not_added(self):
        self.finish("2026-12-04", {"new_items": [{"ko": "a", "en": "Hi there"}]})
        out = self.finish("2026-12-04", {"new_items": [{"ko": "a", "en": "hi there"}, {"ko": "", "en": "  "}]})
        self.assertEqual((out["added"], out["learned_total"]), (0, 1))

    def test_box_caps_at_max(self):
        self.finish("2026-01-01", {"new_items": [{"ko": "a", "en": "X"}]})
        day = 2
        for _ in range(10):
            self.finish(f"2026-03-{day:02d}", {"reviewed": [{"en": "X", "ok": True}]})
            day += 1
        data = json.loads(self.file.read_text())
        self.assertEqual(data["items"][0]["box"], 6)

    def test_max_level_xp_to_next_zero(self):
        out = self.finish("2026-12-04", {"xp": 9999})
        self.assertEqual(out["level"], {"name": "Lv.7 Native-ish", "xp_to_next": 0})


if __name__ == "__main__":
    unittest.main()
