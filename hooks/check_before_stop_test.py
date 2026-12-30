#!/usr/bin/python3
"""check_before_stop.py 시험. 실행: /usr/bin/python3 hooks/check_before_stop_test.py"""
import json
import os
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))


class StopTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "claude")
        os.makedirs(self.home)
        self.go = self.repo("svc", {"go.mod": "module x\n", "main.go": "package main\n"})

        self.now = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, name, files):
        path = os.path.join(self.root, name)
        for file, body in files.items():
            full = os.path.join(path, file)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            with open(full, "w") as f:
                f.write(body)
        subprocess.run(["git", "init", "-q", path], check=True)
        return path

    def say(self, *calls, entry="cli", **stop):
        """calls: 도구 호출 (이름, 입력) 또는 사용자 말(문자열). 훅이 돌려준 글, 조용하면 빈 문자열."""
        rows = []
        for c in ("해 줘",) + calls:
            if isinstance(c, str):
                rows.append({"type": "user", "entrypoint": entry, "message": {"role": "user", "content": c}})
                continue
            rows.append({"type": "assistant", "timestamp": self.now, "cwd": self.go, "message": {
                "content": [{"type": "tool_use", "name": c[0], "input": c[1]}]}})
            rows.append({"type": "user", "entrypoint": entry, "message": {"content": [{"type": "tool_result"}]}})
        path = os.path.join(self.root, "t.jsonl")
        with open(path, "w") as f:
            f.write("깨진 줄 \"user\"\n" + "\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
        data = {"transcript_path": path, "session_id": "s1", "cwd": self.go, "stop_hook_active": False, **stop}
        r = subprocess.run(["/usr/bin/python3", os.path.join(HERE, "check_before_stop.py")],
                           input=json.dumps(data).encode(), env=dict(os.environ, CLAUDE_PASSIVE_HOME=self.home),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((r.returncode, r.stderr.decode()), (0, ""))
        return json.loads(r.stdout.decode())["hookSpecificOutput"]["additionalContext"] if r.stdout else ""

    def edit(self, name="main.go", repo=None):
        return "Edit", {"file_path": os.path.join(repo or self.go, name)}

    # ---------- 정상 ----------
    def test_edit_without_check(self):
        out = self.say(self.edit())
        self.assertIn("main.go", out)
        self.assertIn("go test", out)

    def test_check_after_edit(self):
        for command in ["go test ./...", "cd x && go vet .", "GOFLAGS=-v go test .", "bash -n a.sh",
                        "npm run test:unit", "./gradlew :app:testDebugUnitTest", "vendor/bin/phpunit --filter a",
                        "./hooks/statusline.test.sh", "/usr/bin/python3 hooks/guard_test.py", "curl -s localhost:8080/a"]:
            with self.subTest(command):
                self.assertEqual(self.say(self.edit(), ("Bash", {"command": command})), "")
        self.assertEqual(self.say(self.edit(), ("Skill", {"skill": "verify"})), "")
        self.assertEqual(self.say(self.edit(), ("mcp__stagehand__browser_take_screenshot", {})), "")

    def test_no_code_edit(self):
        self.assertEqual(self.say(), "")
        self.assertEqual(self.say(self.edit("README.md")), "")
        self.assertEqual(self.say(("Read", {"file_path": self.go + "/main.go"})), "")

    def test_each_language(self):
        for files, name, check in [
            ({"package.json": '{"scripts":{"test":"jest"}}', "src/a.ts": ""}, "src/a.ts", "npm run test"),
            ({"phpunit.xml": "", "app/A.php": ""}, "app/A.php", "phpunit"),
            ({"tests.sh": "", "a.sh": "", "a.test.sh": ""}, "a.sh", "a.test.sh"),
            ({"tracker.py": "", "test_tracker.py": ""}, "tracker.py", "test_tracker.py"),
            ({"Makefile": "test:\n\ttrue\n", "a.py": ""}, "a.py", "make test"),
            ({"gradlew": "", "app/A.kt": ""}, "app/A.kt", "gradlew"),
        ]:
            with self.subTest(name):
                repo = self.repo("r" + str(abs(hash(name))), files)
                self.assertIn(check, self.say(self.edit(name, repo)))

    # ---------- 실패·예외 ----------
    def test_silent_without_checks(self):
        repo = self.repo("plain", {"a.py": "", "package.json": '{"scripts":{"start":"x"}}', "b.js": ""})
        self.assertEqual(self.say(self.edit("a.py", repo)), "")
        self.assertEqual(self.say(self.edit("b.js", repo)), "")
        self.assertEqual(self.say(self.edit("없는파일.go")), "")

    def test_broken_input_is_silent(self):
        self.assertEqual(self.say(self.edit(), transcript_path="/없는/파일"), "")

    def test_switches(self):
        self.assertEqual(self.say(self.edit(), stop_hook_active=True), "")
        self.assertEqual(self.say(self.edit(), entry="sdk-cli"), "")
        self.assertEqual(self.say(self.edit(), last_assistant_message="DB 가 없어서 테스트는 돌리지 못했어요."), "")
        self.assertNotEqual(self.say(self.edit(), last_assistant_message="고쳤어요. 문제는 없어요."), "")
        with open(os.path.join(self.home, "passive-off"), "w") as f:
            f.write("check\n")
        self.assertEqual(self.say("다시", self.edit()), "")

    # ---------- 경계값 ----------
    def test_order_and_turn(self):
        test = ("Bash", {"command": "go test ./..."})
        self.assertNotEqual(self.say(test, self.edit()), "")                 # 검사한 뒤에 다시 고쳤다
        self.assertEqual(self.say(self.edit(), "다른 이야기"), "")              # 앞 턴의 수정

    def test_reading_a_test_file_is_not_a_check(self):
        self.assertNotEqual(self.say(self.edit(), ("Bash", {"command": "cat main_test.go; grep x a_test.py"})), "")

    def test_reminds_once(self):
        self.assertNotEqual(self.say(self.edit()), "")
        self.assertEqual(self.say(self.edit()), "")                          # 같은 수정 (같은 시각, 같은 파일)

    def test_edit_through_bash(self):
        with open(os.path.join(self.go, "main.go"), "a") as f:
            f.write("// x\n")
        self.assertIn("main.go", self.say(("Bash", {"command": "sed -i '' s/a/b/ main.go"})))
        self.assertEqual(self.say("다시", ("Bash", {"command": "grep a main.go"})), "")
        old = time.time() - 3600
        os.utime(os.path.join(self.go, "main.go"), (old, old))
        self.assertEqual(self.say("다시", ("Bash", {"command": "sed -i '' s/a/b/ main.go"})), "")   # 다른 때 바뀐 파일


if __name__ == "__main__":
    unittest.main()
