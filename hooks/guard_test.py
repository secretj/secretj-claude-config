#!/usr/bin/python3
"""guard.py 시험. 실행: /usr/bin/python3 hooks/guard_test.py

실제 git 저장소를 임시 폴더에 만들고 훅을 프로세스로 띄운다. 임시 폴더는 삭제 확인에서 빠지므로,
확인이 울려야 하는 경우는 TEMP_DIRS 를 비운 채 함수를 직접 부른다.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import guard  # noqa: E402


def sh(*args, cwd):
    subprocess.run(args, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self.tmp.name)
        self.home = os.path.join(self.root, "claude")
        os.makedirs(os.path.join(self.home, "cache", "passive"))
        self.work, self.other = self.repo("company/app"), self.repo("me/app")
        self.write("git-gate-dirs", f"# 회사\n{self.root}/company\n")
        self.write("private-terms", "Acme\n가나상사\nzq\nre:PROJ-\\d+\n")
        self.visibility("PUBLIC")

    def tearDown(self):
        self.tmp.cleanup()

    def repo(self, name):
        path = os.path.join(self.root, name)
        os.makedirs(path)
        sh("git", "init", "-q", "-b", "main", cwd=path)
        sh("git", "config", "user.email", "t@example.com", cwd=path)
        sh("git", "config", "user.name", "t", cwd=path)
        sh("git", "commit", "-q", "--allow-empty", "-m", "first", cwd=path)
        sh("git", "remote", "add", "origin", "https://github.com/me/app.git", cwd=path)
        sh("git", "update-ref", "refs/remotes/origin/main", "HEAD", cwd=path)
        return path

    def write(self, name, body):
        with open(os.path.join(self.home, name), "w") as f:
            f.write(body)

    def visibility(self, value):
        self.write("cache/passive/visibility.json", json.dumps({"me/app": {"at": time.time(), "is": value}}))

    def put(self, name, body, repo=None):
        with open(os.path.join(repo or self.other, name), "w") as f:
            f.write(body)

    def ask(self, command, cwd=None, tool="Bash", raw=None):
        """확인 이유. 조용히 통과하면 빈 문자열."""
        env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE_GIT_GATE")}
        env["CLAUDE_PASSIVE_HOME"] = self.home
        data = raw if raw is not None else json.dumps(
            {"tool_name": tool, "cwd": cwd or self.other, "tool_input": {"command": command}})
        r = subprocess.run(["/usr/bin/python3", os.path.join(HERE, "guard.py")], input=data.encode(), env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(r.returncode, 0, r.stderr.decode())
        if not r.stdout:
            return ""
        out = json.loads(r.stdout.decode())["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "ask")
        return out["permissionDecisionReason"]


class GateTest(Base):
    def test_asks_inside_gate(self):
        for command, cwd in [
            ("git push", self.work),
            ("git commit -m x", self.work),
            ("git merge main", self.work),
            ("g push", self.work),
            ("gh pr merge 3 --squash", self.work),
            ("gh pr create --fill", self.work),
            # 아래는 옛 훅이 놓치던 것
            (f"git -C {self.work} push", self.other),
            (f"cd {self.work} && git push", self.other),
            (f"cd {self.root} && cd company/app && git push", self.other),
            (f"W={self.work}\ncd $W\ngit push", self.other),
            ("git -c user.name=a commit -m x", self.work),
            (f"git --git-dir={self.work}/.git push", self.other),
            (f"(cd {self.work}; git push)", self.other),
            (f"bash -c 'cd {self.work} && git push'", self.other),
            ("GIT_TRACE=1 git push", self.work),
            ("if true; then git push; fi", self.work),
            ("git status\ngit push", self.work),
            ("xargs -n 30 git push origin < list.txt", self.work),
            ('echo "$(git push)"', self.work),
        ]:
            with self.subTest(command):
                self.assertIn("사람 승인 지점", self.ask(command, cwd))

    def test_silent_outside_gate(self):
        for command, cwd in [
            ("git push", self.other),
            ("git commit -m 'git push 를 고친다'", self.other),
            (f"cd {self.other} && git commit -m x", self.work),
            (f"(cd {self.work}; git status); git push", self.other),
            ("git status && git log --oneline", self.work),
            ("git merge --abort", self.work),
            ("git push --dry-run", self.work),
            ("grep -rn 'git push' .", self.work),
            ("cat > a.sh <<'EOF'\ngit push\nEOF", self.work),
            ("# git push\nls", self.work),
            ("ls", self.work),
        ]:
            with self.subTest(command):
                self.assertEqual(self.ask(command, cwd), "")

    def test_boundary(self):
        self.assertEqual(self.ask("git push", self.repo("company-other/app")), "")     # 이름 앞부분만 같은 폴더
        self.assertIn("알아내지 못했다", self.ask("cd $UNKNOWN && git push", self.work))
        self.assertEqual(self.ask("cd $UNKNOWN && git push"), "")                      # 게이트와 상관없는 세션
        tree = os.path.join(self.root, "tree")
        sh("git", "worktree", "add", "-q", tree, cwd=self.work)
        self.assertIn("사람 승인", self.ask("git push", tree))                         # 밖에 만든 worktree
        self.write("git-gate-dirs", f"{self.root}/company\n!{self.root}/company/app\n")
        self.assertEqual(self.ask("git push", self.work), "")                          # ! 예외
        self.write("git-gate-dirs", "# 비어 있다\n")
        self.assertEqual(self.ask("cd $UNKNOWN && git push", self.work), "")

    def test_folder_that_does_not_exist_yet(self):
        new = os.path.join(self.root, "new-tree")
        self.assertIn("사람 승인", self.ask(f"git worktree add -q {new} && cd {new} && git merge x", self.work))
        self.assertIn("사람 승인", self.ask(f"cd {self.work} && git worktree add {new}; git -C {new} push"))
        self.assertEqual(self.ask(f"git clone x {new} && cd {new} && git merge y"), "")

    def test_remote_and_script(self):
        for command in ["ssh host 'set -e; cd /srv/app; git reset -q --hard origin/main'",
                        "ssh host 'bash -s' <<'EOF'\ncd /srv/app && git merge x\nEOF",
                        "cat > /tmp/a.sh <<'EOF'\nset -e\ngit push origin x\nEOF\nbash /tmp/a.sh"]:
            with self.subTest(command):
                self.assertIn("사람 승인", self.ask(command, self.work))
                self.assertEqual(self.ask(command, self.other), "")
        self.assertEqual(self.ask("ssh host 'cd /srv/app; git status; git log'", self.work), "")
        self.assertEqual(self.ask("ssh host 'git merge --abort'", self.work), "")

    def test_failure_goes_to_ask(self):
        self.assertIn("다 읽지 못했다", self.ask("git push origin 'main", self.work))
        self.assertEqual(self.ask("echo 'git status", self.work), "")
        self.assertEqual(self.ask("", raw="not json"), "")
        self.assertEqual(self.ask("", raw="[]"), "")
        self.assertEqual(self.ask("git push", self.work, tool="Read"), "")

    def test_off_switch_and_log(self):
        self.ask("git push", self.work)
        with open(os.path.join(self.home, "cache/passive/log.jsonl")) as f:
            row = json.loads(f.readline())
        self.assertEqual((row["item"], row["kind"]), ("guard", "git-push"))
        self.write("passive-off", "guard\n")
        self.assertEqual(self.ask("git push", self.work), "")


class DestructiveTest(Base):
    def hit(self, command, cwd=None, temp=()):
        saved, guard.TEMP_DIRS = guard.TEMP_DIRS, set(temp)
        try:
            found = [guard.destructive(c) for c in guard.calls_of(command, cwd or self.other)]
        finally:
            guard.TEMP_DIRS = saved
        return next((f[0] for f in found if f), "")

    def test_asks(self):
        for command, kind in [
            ("git reset --hard HEAD~1", "git-reset-hard"),
            ("git clean -fdx", "git-clean"),
            ("git push --force", "git-push-force"),
            ("git push -f origin main", "git-push-force"),
            ("git push --force-with-lease=main", "git-push-force"),
            ("git push origin +main", "git-push-force"),
            ("git push origin :main", "git-push-delete"),
            ("git push origin --delete master", "git-push-delete"),
            ("rm -rf ~", "rm"), ("rm -rf /", "rm"), ("rm -rf ~/Desktop/source", "rm"), ("rm -fr $HOME/Desktop", "rm"),
            ("rm -r --force /etc", "rm"), ("rm -rf *", "rm"), ("rm -rf .git", "rm"), ("rm -rf .", "rm"),
            ("rm -rf $UNKNOWN/", "rm"), ("rm -rf \"$UNKNOWN\"", "rm"),
            (f"rm -rf {self.root}/me", "rm"),                  # 저장소를 담은 폴더
        ]:
            with self.subTest(command):
                self.assertEqual(self.hit(command), kind)

    def test_silent(self):
        os.makedirs(os.path.join(self.other, "node_modules/a"))
        for command in ["git reset HEAD a", "git reset --soft HEAD~1", "git clean -n", "git clean -fdn",
                        "git branch -d merged", "git push origin main", "git push -u origin feat",
                        "git push origin --delete feat", "git push origin :feat", "S=$(mktemp -d); rm -rf $S",
                        'S="$(mktemp -d)"\nrm -rf "$S"',
                        "rm -rf node_modules", "rm -rf ./node_modules/a", "rm -f a.txt", "rm a", "rm -rf dist 2>/dev/null",
                        "echo rm -rf /", "git checkout -b fix"]:
            with self.subTest(command):
                self.assertEqual(self.hit(command), "")

    def test_branch_delete_asks_only_for_unpushed_commits(self):
        sh("git", "branch", "done", cwd=self.other)
        self.assertEqual(self.hit("git branch -D done"), "")
        self.assertEqual(self.hit("git branch -D 없는브랜치"), "")
        sh("git", "checkout", "-qb", "local", cwd=self.other)
        sh("git", "commit", "-q", "--allow-empty", "-m", "x", cwd=self.other)
        sh("git", "checkout", "-q", "main", cwd=self.other)
        self.assertEqual(self.hit("git branch -D done local"), "git-branch-D")
        self.assertEqual(self.hit("git branch -D $B"), "git-branch-D")

    def test_temp_boundary(self):
        self.assertEqual(self.hit("git reset --hard; rm -rf .", temp=[self.root]), "")   # 임시 폴더 안
        self.assertEqual(self.hit(f"rm -rf {self.root}/*", temp=[self.root]), "rm")      # 임시 폴더 전체


class LeakTest(Base):
    def test_staged(self):
        self.put("a.md", "하나\nacme 서버\n")
        sh("git", "add", "a.md", cwd=self.other)
        self.assertIn("a.md:2 금지 낱말 'acme'", self.ask("git commit -m x"))

    def test_add_and_commit_in_one_command(self):
        self.put("new.md", "가나상사는\n")
        self.assertEqual(self.ask("git commit -m x"), "")                       # 아직 add 하지 않은 파일
        self.assertIn("new.md:1", self.ask("git add -A && git commit -m x"))
        self.put("ok.md", "괜찮다\n")
        self.assertEqual(self.ask("git add ok.md && git commit -m x"), "")       # 다른 파일만 올린다

    def test_message_and_pr_body(self):
        self.assertIn("메시지", self.ask("git commit --allow-empty -m 'PROJ-12 고침'"))
        self.assertIn("메시지", self.ask("git commit -F - <<'EOF'\n가나상사 대응\nEOF"))
        self.assertIn("메시지", self.ask("gh pr create --title a --body \"$(cat <<'EOF'\nAcme\nEOF\n)\""))
        self.put("body.md", "x\nAcme\n")
        self.assertIn("body.md:2", self.ask("gh pr edit 1 --body-file body.md"))

    def test_push_scans_unpushed_commits(self):
        self.put("a.md", "Acme\n")
        sh("git", "add", "a.md", cwd=self.other)
        sh("git", "commit", "-qm", "x", cwd=self.other)
        self.assertIn("a.md:1", self.ask("git push"))
        sh("git", "update-ref", "refs/remotes/origin/main", "HEAD", cwd=self.other)
        self.assertEqual(self.ask("git push"), "")                              # 이미 나간 내용은 다시 묻지 않는다

    def test_tokens(self):
        fake = "ghp_" + "a1B2" * 9
        self.put("env.txt", f"T={fake}\n")
        reason = self.ask("git add . && git commit -m x")
        self.assertIn("GitHub 토큰", reason)
        self.assertNotIn(fake, reason)                                          # 값은 보여 주지 않는다

    def test_silent(self):
        self.put("a.md", "acme\n")
        sh("git", "add", "a.md", cwd=self.other)
        self.visibility("PRIVATE")
        self.assertEqual(self.ask("git commit -m x"), "")
        self.visibility("PUBLIC")
        sh("git", "commit", "-qm", "x", cwd=self.other)
        sh("git", "rm", "-q", "a.md", cwd=self.other)
        self.assertEqual(self.ask("git commit -m 지움"), "")                     # 지운 줄은 묻지 않는다

    def test_boundary(self):
        self.put("a.md", "zqlint 설정, a.zq 파일\n")
        self.assertEqual(self.ask("git add a.md && git commit -m x"), "")        # 짧은 영문은 낱말 단위
        self.put("a.md", "ZQ 연동\n")
        self.assertIn("'ZQ'", self.ask("git add a.md && git commit -m x"))
        path = self.repo("me/acme-tools")
        self.assertEqual(self.ask(f"cd {path} && git commit --allow-empty -m x"), "")   # 경로의 낱말
        self.write("passive-off", "leak\n")
        self.assertEqual(self.ask("git add a.md && git commit -m x"), "")


if __name__ == "__main__":
    unittest.main()
