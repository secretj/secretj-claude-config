#!/usr/bin/python3
"""PreToolUse 훅 - 되돌리기 어려운 명령과 공개 유출을 실행 직전에 사람에게 확인받는다.

차단(deny)이 아니라 확인(ask)이다. 문제가 없으면 아무것도 출력하지 않는다.

guard  1. 게이트 폴더의 git commit, push, merge 와 gh pr create, merge
       2. 모든 폴더의 git reset --hard, clean -f, branch -D, 강제 push, 넓은 범위의 rm -r
leak   공개 GitHub 저장소로 나갈 내용에 로컬 금지 낱말이나 토큰 모양이 있는지

설정 (모두 로컬 파일이다. 공개 저장소에 넣지 않는다)
  ~/.claude/git-gate-dirs   게이트 폴더. 한 줄에 하나. 앞에 ! 를 붙이면 그 폴더는 예외
  ~/.claude/private-terms   금지 낱말. 한 줄에 하나. re: 로 시작하면 정규식
  ~/.claude/passive-off     guard 나 leak 을 적으면 그 항목만 꺼진다

한계: 이미 있던 스크립트 파일 안의 git 과 rm, 별칭, 목록에 없는 이름은 못 본다.
"""
import json
import os
import re
import shlex
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from passive_common import CACHE, CLAUDE, HOME, git, is_off, lines_of, record, under  # noqa: E402

PUNCT = ";&|()<>\n"
KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{", "}", "time"}
WRAPPERS = {"sudo", "command", "env", "nohup", "exec", "builtin"}
GIT_VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env"}
RISKY = re.compile(r"\bg(?:it)?\b[^\n]*\b(commit|push|merge|reset|clean|branch)\b|\bgh\s+pr\b|\brm\s+-\w*[rR]")
SCRIPT_WRITE = re.compile(r"(?:^|[;&|(\n])\s*(?:[A-Z_]+=\S*\s+)*git(?:\s+-[Cc]\s+\S+)*\s+(?:(commit|push|merge)\b(?!\s+--abort)|reset\b[^;&|\n]*--hard)")
TEMP_DIRS = {os.path.realpath(p) for p in
             ("/tmp", "/var/folders", os.environ.get("TMPDIR") or "/tmp", os.path.join(CLAUDE, "jobs"))}
KEEP_BRANCHES = {"main", "master", "develop", "production", "pre-production", "staging", "release"}
TOKENS = [
    ("GitHub 토큰", r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,})"),
    ("API 키", r"\b(?:sk-[A-Za-z0-9_-]{24,}|napi_[a-z0-9]{30,}|AKIA[0-9A-Z]{16}|xox[abpr]-[A-Za-z0-9-]{20,})"),
    ("JWT", r"\beyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{15,}\."),
    ("개인 키", r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
]


# ── 명령 읽기 ────────────────────────────────────────────────

class Call:
    """명령 하나. cwd 가 None 이면 실행 폴더를 알아내지 못한 것이다."""
    def __init__(self, argv, cwd, env):
        self.argv, self.cwd, self.env = argv, cwd, env


def expand(word, env):
    """~ 와 $변수 를 푼다. 모르는 변수가 있으면 None."""
    unknown = []

    def sub(m):
        value = env.get(m.group(1) or m.group(2))
        if value is None:
            unknown.append(m.group(0))
            return ""
        return value
    out = re.sub(r"\$(?:\{(\w+)\}|(\w+))", sub, word)
    if unknown or "$" in out or "`" in out:
        return None
    return HOME + out[1:] if out == "~" or out.startswith("~/") else out


def resolve(word, cwd, env):
    path = expand(word, env)
    if path is None:
        return None
    if not os.path.isabs(path):
        if cwd is None:
            return None
        path = os.path.join(cwd, path)
    return os.path.normpath(path)


def split_heredocs(text):
    """(heredoc 본문을 뺀 명령, heredoc 본문 줄 목록)"""
    out, bodies, end = [], [], None
    for line in text.split("\n"):
        if end is not None:
            if line.strip() == end:
                end = None
            else:
                bodies.append(line)
            continue
        out.append(line)
        m = re.search(r"(?<!<)<<-?\s*(['\"]?)(\w+)\1", line)
        if m:
            end = m.group(2)
    return "\n".join(out), bodies


def tokenize(text):
    text = split_heredocs(text)[0].replace("\\\n", " ")
    text = re.sub(r"(?m)^\s*#.*$", "", text)
    lex = shlex.shlex(text, posix=True, punctuation_chars=PUNCT)
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    return list(lex)


def inner_commands(word):
    """큰따옴표 안의 $( ... ) 내용."""
    for m in re.finditer(r"\$\(", word):
        depth, i = 1, m.end()
        while i < len(word) and depth:
            depth += {"(": 1, ")": -1}.get(word[i], 0)
            i += 1
        yield word[m.end():i - (0 if depth else 1)]


def calls_of(text, cwd, env=None, level=0):
    """명령줄을 실행 순서대로 Call 목록으로 바꾼다. cd 와 변수 대입을 따라간다."""
    if env is None:
        env = {k: v for k, v in os.environ.items() if k in ("PWD", "USER") or k.startswith("CLAUDE_")}
        env.update(HOME=HOME, TMPDIR=os.environ.get("TMPDIR", "/tmp"), PWD=cwd)
    found, words, stack, skip_next, waiting = [], [], [], False, None

    def flush():
        nonlocal cwd, words, waiting
        argv, words = words, []
        if argv and waiting and argv[0] == "mktemp":
            env[waiting] = os.path.join(env["TMPDIR"], "mktemp")
        waiting = None
        for word in argv:
            if level < 3 and "$(" in word:
                for inner in inner_commands(word):
                    try:
                        found.extend(calls_of(inner, cwd, dict(env), level + 1))
                    except ValueError:
                        pass
        while argv:
            m = re.match(r"(\w+)=(.*)$", argv[0], re.S)
            if m:
                made = re.match(r"\$\(\s*mktemp\b", m.group(2))
                value = os.path.join(env["TMPDIR"], "mktemp") if made else None if "$(" in m.group(2) or m.group(2).endswith("$") else expand(m.group(2), env)
                env[m.group(1)] = value
                if value is None:
                    waiting = m.group(1)        # 이름=$( 다음 명령이 mktemp 면 임시 폴더다
            elif argv[0] in KEYWORDS or argv[0] in WRAPPERS or argv[0] == "export":
                pass
            else:
                break
            argv = argv[1:]
        if not argv:
            return
        if argv[0] == "xargs":
            argv = argv[next((i for i, a in enumerate(argv) if a in ("git", "g", "gh", "rm")), 0):]
        name = os.path.basename(argv[0])
        name = "git" if name == "g" else name        # g 는 git 의 별칭으로 쓴다
        if name == "for" and len(argv) > 1:
            env[argv[1]] = None
        elif name in ("cd", "pushd"):
            args = [a for a in argv[1:] if a == "-" or not a.startswith("-")]
            cwd = None if args[:1] == ["-"] else resolve(args[0] if args else "~", cwd, env)
        elif name in ("bash", "sh", "zsh") and level < 3 and any(re.match(r"-\w*c$", a) for a in argv[1:-1]):
            script = argv[[i for i, a in enumerate(argv) if re.match(r"-\w*c$", a)][0] + 1]
            found.extend(calls_of(script, cwd, dict(env), level + 1))
        else:
            found.append(Call([name] + argv[1:], cwd, dict(env)))

    for token in tokenize(text):
        if token and all(c in PUNCT for c in token):
            if any(c in "<>" for c in token) and "\n" not in token and "(" not in token:
                skip_next = True
                continue
            flush()
            for c in token:
                if c == "(":
                    stack.append(cwd)
                elif c == ")" and stack:
                    cwd = stack.pop()
            skip_next = False
        elif skip_next:
            skip_next = False
        else:
            words.append(token)
    flush()
    return found


class GitCall:
    def __init__(self, call):
        self.dir, self.verb, self.args = call.cwd, "", []
        args = call.argv[1:]
        while args and args[0].startswith("-"):
            opt, eq, value = args[0].partition("=")
            args = args[1:]
            if opt in GIT_VALUE_OPTS and not eq:
                value, args = (args[0], args[1:]) if args else ("", [])
            if opt in ("-C", "--work-tree"):
                self.dir = resolve(value, self.dir, call.env)
            elif opt == "--git-dir":
                path = resolve(value, self.dir, call.env)
                self.dir = path[:-5] if path and path.endswith("/.git") else path
        if args:
            self.verb, self.args = args[0], args[1:]

    def has(self, short, *long):
        """짧은 옵션은 묶어 쓴 것(-fd)도 찾는다."""
        for a in self.args:
            if a == "--":
                break
            if a.split("=")[0] in long or (short and re.match(r"-[A-Za-z]+$", a) and short in a[1:]):
                return True
        return False


# ── guard ───────────────────────────────────────────────────

def gate_dirs():
    raw = [x for x in os.environ.get("CLAUDE_GIT_GATE_DIRS", "").split(":") if x]
    raw = raw or lines_of(os.environ.get("CLAUDE_GIT_GATE_CONFIG") or os.path.join(CLAUDE, "git-gate-dirs"))
    gates, excepts = [], []
    for row in raw:
        path = os.path.realpath(os.path.expanduser(row.lstrip("!").strip()))
        (excepts if row.startswith("!") else gates).append(path)
    return gates, excepts


def in_gate(places, dirs):
    gates, excepts = dirs
    if any(under(p, e) for p in places for e in excepts):
        return False
    return any(under(p, g) for p in places for g in gates)


def near_gate(cwd, text, dirs):
    """게이트 폴더의 일인가. 세션 폴더와 명령에 나온 경로로 본다. 실행 폴더를 알 수 없을 때 쓴다."""
    gates, _ = dirs
    short = [g.replace(os.path.realpath(HOME), "~", 1) for g in gates]
    return in_gate([os.path.realpath(cwd)], dirs) or any(g in text for g in gates + short)


def gated(path, dirs, near):
    """이 폴더의 저장소가 게이트 안인가.

    worktree 는 본 저장소 위치로도 본다. 아직 없는 폴더(같은 명령의 git worktree add)와
    알아내지 못한 폴더는 near 를 따른다."""
    common = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], path) \
        if path is not None and os.path.isdir(path) else None
    if not common:
        return near or (path is not None and in_gate([os.path.realpath(path)], dirs))
    return in_gate([os.path.realpath(path), os.path.realpath(os.path.dirname(common.strip()))], dirs)


def is_temp(path):
    return path is not None and any(under(os.path.realpath(path), t) for t in TEMP_DIRS)


def broad(word, call):
    """이 rm -r 대상이 넓은가. 넓으면 보여 줄 이름, 아니면 None."""
    path = resolve(word, call.cwd, call.env)
    if path is None:
        return word if re.match(r"\$\{?\w+\}?/?\*?$", word) else None
    if os.path.basename(path) in ("*", ".*"):
        path = os.path.dirname(path)
    if is_temp(path):
        return path if os.path.realpath(path) in TEMP_DIRS else None
    depth = len(os.path.relpath(path, HOME if under(path, HOME) else "/").split("/"))
    if path in ("/", HOME) or under(HOME, path) or depth <= 2 or os.path.basename(path) == ".git":
        return path
    if os.path.islink(path):                    # 링크만 지워진다
        return None
    try:
        names = os.listdir(path)
    except OSError:
        return None
    if ".git" in names or any(os.path.exists(os.path.join(path, n, ".git")) for n in names[:300]):
        return path
    return None


def pushed(branch, path):
    """이 브랜치의 커밋이 모두 원격에 있는가. 확인하지 못하면 아니라고 본다."""
    if not branch or not path or not os.path.isdir(path):
        return False
    if git(["rev-parse", "--verify", "-q", "refs/heads/" + branch], path) is None:
        return True                             # 없는 브랜치라 잃을 것이 없다
    return git(["rev-list", "-n1", "refs/heads/" + branch, "--not", "--remotes"], path) == ""


def destructive(call):
    if call.argv[0] == "rm":
        opts = [a for a in call.argv[1:] if a.startswith("-")]
        if any(a == "--recursive" or re.match(r"-\w*[rR]", a) for a in opts):
            hits = [b for b in (broad(a, call) for a in call.argv[1:] if not a.startswith("-")) if b]
            if hits:
                return "rm", "넓은 범위 삭제: " + ", ".join(hits[:3])
        return None
    if call.argv[0] != "git":
        return None
    g = GitCall(call)
    if is_temp(g.dir):
        return None
    if g.verb == "reset" and g.has("", "--hard"):
        return "git-reset-hard", "git reset --hard: 커밋하지 않은 변경이 사라진다"
    if g.verb == "clean" and g.has("f", "--force") and not g.has("n", "--dry-run"):
        return "git-clean", "git clean -f: 추적하지 않는 파일이 지워진다"
    if g.verb == "branch" and (g.has("D") or (g.has("d", "--delete") and g.has("f", "--force"))):
        names = [expand(a, call.env) for a in g.args if not a.startswith("-")]
        lost = [n or "이름 모름" for n in names if not pushed(n, g.dir)]
        return ("git-branch-D", "git branch -D: 원격에 없는 커밋이 사라진다: " + ", ".join(lost[:3])) if lost else None
    if g.verb == "push":
        names = [a for a in g.args if not a.startswith("-")][1:]
        if g.has("f", "--force", "--force-with-lease", "--mirror") or any(a.startswith("+") for a in names):
            return "git-push-force", "원격 브랜치를 덮어쓰는 push"
        gone = names if g.has("d", "--delete") else [a[1:] for a in names if re.match(r":\S", a)]
        if KEEP_BRANCHES & {re.sub("^refs/heads/", "", a) for a in gone}:
            return "git-push-delete", "원격의 기준 브랜치를 지우는 push: " + ", ".join(gone[:3])
    return None


def gated_write(call, dirs, near):
    if call.argv[0] == "git":
        g = GitCall(call)
        if g.verb not in ("commit", "push", "merge") or g.has("", "--dry-run", "--abort"):
            return None
        kind, path = "git-" + g.verb, g.dir
    elif call.argv[0] == "gh" and call.argv[1:2] == ["pr"] and call.argv[2:3] in (["create"], ["merge"]):
        kind, path = "gh-pr-" + call.argv[2], call.cwd
    else:
        return None
    if not gated(path, dirs, near):
        return None
    where = "실행 폴더를 알아내지 못했다" if path is None else "게이트 폴더"
    return kind, f"사람 승인 지점 [{kind}] - {where}. 준비까지만 하고 실행은 사용자가 결정한다"


def hidden_write(calls, bodies, near):
    """ssh 로 서버에서 돌리거나, 방금 쓴 스크립트로 돌리는 git 쓰기. 폴더를 따질 수 없어 글자로 찾는다."""
    if not near:
        return None
    remote = [c for c in calls if c.argv[0] == "ssh"]
    runs = remote or [c for c in calls if c.argv[0] in ("bash", "sh", "zsh", "source", ".") or "/" in c.argv[0]]
    lines = (bodies if runs else []) + [a for c in remote for a in c.argv[1:]]
    m = next(filter(None, (SCRIPT_WRITE.search(line) for line in lines)), None)
    if not m:
        return None
    verb = m.group(1) or "reset-hard"
    where = "ssh 로 실행하는 서버 명령" if remote else "이 명령이 만들어 실행하는 스크립트"
    return "script-git-" + verb, f"사람 승인 지점 [git-{verb}] - {where}. 준비까지만 하고 실행은 사용자가 결정한다"


# ── leak ────────────────────────────────────────────────────

def patterns():
    rows = []
    for term in lines_of(os.path.join(CLAUDE, "private-terms")):
        if term.startswith("re:"):
            body = term[3:].strip()
        else:
            body = re.escape(term)
            if re.fullmatch(r"[\x21-\x7e]{1,4}", term):    # 짧은 영문은 다른 낱말이나 확장자로 자주 나온다
                body = r"(?<![A-Za-z0-9.])" + body + r"(?![A-Za-z0-9])"
        try:
            rows.append(("금지 낱말", re.compile(body, re.I)))
        except re.error:
            print(f"private-terms 의 정규식을 읽지 못했다: {term[:20]}", file=sys.stderr)
    return rows + [(name, re.compile(body)) for name, body in TOKENS]


def public_repo(path):
    """origin 이 공개 GitHub 저장소면 이름, 아니면 None. 확인하지 못하면 공개로 보고 검사한다."""
    url = git(["remote", "get-url", "origin"], path)
    m = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", (url or "").strip())
    if not m:
        return None
    name, store = m.group(1), os.path.join(CACHE, "visibility.json")
    try:
        with open(store) as f:
            known = json.load(f)
    except (OSError, ValueError):
        known = {}
    seen = known.get(name)
    if not seen or time.time() - seen["at"] > 86400:
        try:
            r = subprocess.run(["gh", "repo", "view", name, "--json", "visibility", "-q", ".visibility"],
                               timeout=8, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            value = r.stdout.decode().strip()
        except (OSError, subprocess.SubprocessError):
            value = ""
        if not value:
            return name
        seen = known[name] = {"at": time.time(), "is": value}
        try:
            os.makedirs(CACHE, exist_ok=True)
            with open(store, "w") as f:
                json.dump(known, f)
        except OSError:
            pass
    return name if seen["is"] == "PUBLIC" else None


def added_lines(diff):
    """diff 에서 (파일:줄, 내용). 커밋 메시지 줄도 함께 낸다."""
    name, number, in_diff = "", 0, False
    for line in diff.split("\n"):
        if line.startswith("\x01"):
            name, in_diff = "커밋 메시지 " + line[1:].strip(), False
        elif line.startswith("diff --git "):
            in_diff = True
        elif in_diff and line.startswith("+++ "):
            name = line[6:] if line.startswith("+++ b/") else line[4:]
        elif in_diff and line.startswith("@@"):
            m = re.search(r"\+(\d+)", line)
            number = int(m.group(1)) if m else 0
        elif in_diff and line.startswith("+"):
            yield f"{name}:{number}", line[1:]
            number += 1
        elif in_diff and line.startswith(" "):
            number += 1
        elif not in_diff and line.strip():
            yield name, line


def message_rows(call, bodies):
    """커밋 메시지나 PR 본문으로 나갈 글. 명령줄 전체를 보면 폴더 경로의 낱말까지 걸린다."""
    rows, takes = [], {"-m", "--message", "-t", "--title", "-b", "--body", "-n", "--notes"}
    files = {"-F", "--file", "--body-file", "--notes-file"}
    pairs = list(zip(call.argv, call.argv[1:])) + [tuple(a.split("=", 1)) for a in call.argv if a.startswith("--") and "=" in a]
    for opt, value in pairs:
        joined = re.match(r"-[a-zA-Z]*m$", opt) and call.argv[0] == "git"
        if opt in takes or joined:
            rows += [("메시지", line) for line in (bodies if "<<" in value else value.split("\n"))]
        elif opt in files:
            path = resolve(value, call.cwd, call.env)
            if value == "-":
                rows += [("메시지", line) for line in bodies]
            elif path and os.path.isfile(path):
                with open(path, encoding="utf-8", errors="replace") as f:
                    rows += [(f"{value}:{i}", line) for i, line in enumerate(f, 1)]
    return rows


def outgoing(call, added, bodies):
    """이 명령이 공개 저장소로 내보낼 (위치, 내용) 과 저장소 이름."""
    if call.argv[0] == "gh":
        if call.argv[1:2] not in (["pr"], ["issue"], ["release"]) or \
                call.argv[2:3] not in (["create"], ["edit"], ["comment"], ["review"]):
            return None, []
        repo = public_repo(call.cwd) if call.cwd and os.path.isdir(call.cwd) else None
        return repo, message_rows(call, bodies)
    g = GitCall(call)
    if g.verb == "add":
        paths = [a for a in g.args if not a.startswith("-")]
        added.setdefault(g.dir, []).extend(paths or ["."])
        return None, []
    if g.verb not in ("commit", "push") or not g.dir or not os.path.isdir(g.dir):
        return None, []
    repo = public_repo(g.dir)
    if not repo:
        return None, []
    if g.verb == "push":
        names = [a for a in g.args if not a.startswith("-")][1:]
        ref = names[0].lstrip("+").split(":")[0] if names else "HEAD"
        if git(["rev-parse", "--verify", "-q", ref], g.dir) is None:
            ref = "HEAD"
        return repo, added_lines(git(["log", "-p", "--format=%x01%h%n%B", ref, "--not", "--remotes"], g.dir) or "")
    rows = message_rows(call, bodies)
    rows += added_lines(git(["diff", "--cached"], g.dir) or "")
    paths = added.get(g.dir, []) + (["."] if g.has("a", "--all") else [])
    if paths:                                   # 같은 명령의 git add 는 아직 실행 전이다
        rows += added_lines(git(["diff", "--", *paths], g.dir) or "")
        if added.get(g.dir):
            for name in (git(["ls-files", "-o", "--exclude-standard", "--", *paths], g.dir) or "").split("\n")[:300]:
                full = os.path.join(g.dir, name)
                if name and os.path.isfile(full) and os.path.getsize(full) < 1_000_000:
                    with open(full, encoding="utf-8", errors="replace") as f:
                        rows += [(f"{name}:{i}", line) for i, line in enumerate(f, 1)]
    return repo, rows


def leaks(calls, text):
    added, rules, bodies = {}, patterns(), split_heredocs(text)[1]
    for call in calls:
        if call.argv[0] not in ("git", "gh"):
            continue
        repo, rows = outgoing(call, added, bodies)
        if not repo:
            continue
        hits = []
        for where, line in rows:
            for kind, rule in rules:
                m = rule.search(line)
                if m:
                    shown = f"{kind} '{m.group(0)[:30]}'" if kind == "금지 낱말" else kind
                    hits.append(f"{where} {shown}")
        if hits:
            hits = list(dict.fromkeys(hits))
            more = f" 외 {len(hits) - 5}건" if len(hits) > 5 else ""
            return "leak", f"공개 저장소 {repo} 로 나갈 내용에 확인할 표현이 있다: " + ", ".join(hits[:5]) + more
    return None


# ── 실행 ────────────────────────────────────────────────────

def check(data):
    """[(항목, 종류, 이유)]"""
    text = (data.get("tool_input") or {}).get("command") or ""
    cwd = data.get("cwd") or os.getcwd()
    if data.get("tool_name") != "Bash" or not re.search(r"\b(git|g|gh|rm)\b", text):
        return []
    out = []
    try:
        calls = calls_of(text, cwd)
    except ValueError:                          # 따옴표가 안 맞는 등 못 읽은 명령
        return [("guard", "unread", "명령을 다 읽지 못했다. 되돌리기 어려운 git 이나 삭제가 있는지 확인한다")] \
            if RISKY.search(split_heredocs(text)[0]) else []
    if not is_off("guard"):
        dirs = gate_dirs()
        near = near_gate(cwd, text, dirs)
        for call in calls:
            hit = destructive(call) or gated_write(call, dirs, near)
            if hit:
                out.append(("guard", *hit))
        hit = hidden_write(calls, split_heredocs(text)[1], near)
        if hit and not out:
            out.append(("guard", *hit))
    if not is_off("leak"):
        hit = leaks(calls, text)
        if hit:
            out.append(("leak", *hit))
    return out


def main():
    data = {}
    try:
        data = json.load(sys.stdin)
        hits = check(data)
    except Exception as e:                      # 훅의 버그가 위험한 명령을 통과시키지 않게 한다
        text = str((data.get("tool_input") or {}).get("command") or "") if isinstance(data, dict) else ""
        hits = [("guard", "error", f"확인 훅 오류({type(e).__name__}). 명령을 직접 확인한다")] if RISKY.search(text) else []
    if not hits:
        return
    for item, kind, _ in hits:
        record(item, kind, data.get("cwd") or "")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "ask",
        "permissionDecisionReason": " / ".join(dict.fromkeys(r for _, _, r in hits)),
    }}, ensure_ascii=False))


if __name__ == "__main__":
    main()
