#!/usr/bin/python3
"""Stop 훅 - 코드를 고친 뒤 검사를 돌리지 않고 답변을 끝내려 하면 Claude 에게 한 번 돌려보낸다.

사용자가 마지막으로 말한 뒤의 도구 호출을 대화 기록에서 읽는다. 아래가 모두 참일 때만 알린다.
  1. 코드 파일을 고쳤다 (Edit, Write, 또는 Bash 로 고친 것)
  2. 그 파일의 저장소에 돌릴 수 있는 검사가 있다
  3. 마지막으로 고친 뒤에 검사를 돌린 흔적이 없다
  4. 답변에서 검사를 못 돌렸다고 스스로 밝히지 않았다

같은 수정에는 한 번만 알린다. 무인 실행(claude -p, SDK)에는 끼어들지 않는다. 오류가 나면 조용히 지나간다.
끄기: ~/.claude/passive-off 에 check 를 적는다.
한계: 서브에이전트가 고친 파일은 못 본다. 검사가 통과했는지는 보지 않는다.
"""
import calendar
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
from passive_common import CACHE, git, is_off, record  # noqa: E402

CODE = {".go", ".php", ".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".kt", ".java", ".rs", ".sh"}
NODE = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue"}
# 읽거나 옮기기만 하는 명령. 이름에 test 가 들어간 파일을 다뤄도 검사가 아니다
READERS = {"cat", "sed", "grep", "rg", "ls", "head", "tail", "git", "g", "wc", "cp", "mv", "rm", "find", "echo",
           "printf", "chmod", "mkdir", "touch", "diff", "open", "code", "gh", "awk"}
CHECK = re.compile(r"""
    \bgo\s+(test|vet|build|run)\b | \bgofmt\b | \bgolangci-lint\b | \bstaticcheck\b
  | \b(npm|pnpm|yarn|bun)\s+(run\s+)?[\w:-]*(test|lint|check|build|tsc)[\w:-]* | \bnode\s+--(test|check)\b
  | \b(tsc|eslint|vitest|jest|playwright|biome)\b
  | \b(phpunit|phpstan|pest|pint|php-cs-fixer)\b | \bphp\s+-l\b | \bartisan\s+test\b | \bcomposer\s+[\w:-]*(test|check|stan|lint)
  | \b(pytest|unittest|ruff|mypy|py_compile|compileall|pyright)\b
  | \bgradlew?\b.*\b\w*([tT]est|[bB]uild|[cC]heck|[lL]int|assemble\w*|install\w*)\b | \bmvn\b | \bcargo\s+(test|check|clippy|build)\b
  | \bmake\s+[\w-]*(test|check|lint|build)\b | \b(bash|sh|zsh)\s+-n\b | \bshellcheck\b
  | [\w./-]*test[\w-]*\.(sh|py|js|ts|cjs|mjs|php)\b | \bcurl\b.*\b(localhost|127\.0\.0\.1)\b
""", re.X)
CHECK_TOOLS = re.compile(r"browser_(navigate|click|snapshot|take_screenshot|evaluate)$|stagehand_|claude-in-chrome__")
CHECK_SKILLS = {"verify", "smoke-test", "test-affected", "workcheck", "run", "branch-diff"}
ADMITS = re.compile(r"(검사|테스트|시험|빌드|검증)[^.\n]{0,20}(못 ?(돌|했|하)|안 ?(돌|했)|돌리지 ?(못|않|는)|하지 ?(못|않)|건너뛰|수단이 없)")


def turn_calls(path):
    """마지막 사용자 말 뒤의 도구 호출 [(시각, 도구, 입력)] 과 실행 방식."""
    calls, entry = [], ""
    with open(path, encoding="utf-8") as f:
        for line in f:
            if '"user"' not in line and '"assistant"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("isSidechain"):
                continue
            content = (d.get("message") or {}).get("content")
            blocks = content if isinstance(content, list) else []
            if d.get("type") == "user":
                entry = d.get("entrypoint") or entry
                if not d.get("isMeta") and not any(b.get("type") == "tool_result" for b in blocks):
                    calls = []
            elif d.get("type") == "assistant":
                stamp = re.sub(r"\.\d+Z$", "", d.get("timestamp") or "").rstrip("Z")
                at = calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%S")) if stamp else 0
                calls += [(at, b.get("name") or "", b.get("input") or {}, d.get("cwd") or "")
                          for b in blocks if b.get("type") == "tool_use"]
    return calls, entry


def is_check(name, args):
    if name == "Skill":
        return (args.get("skill") or "").split(":")[-1] in CHECK_SKILLS
    if name != "Bash":
        return bool(CHECK_TOOLS.search(name))
    for part in re.split(r"[;&|\n(]+", args.get("command") or ""):
        words = [w for w in part.split() if not re.match(r"\w+=", w)]
        if words and os.path.basename(words[0]) not in READERS and CHECK.search(part):
            return True
    return False


def bash_edits(at, command, cwd):
    """Bash 가 고친 코드 파일. 명령에 이름이 나오고, 바뀐 시각이 명령 뒤인 것만 센다."""
    if not re.search(r">|\btee\b|\bsed\s+-i|\bpython3?\b|\bperl\b|\bpatch\b|\bgit\s+apply\b", command):
        return []
    places = {cwd} | {os.path.expanduser(m) for m in re.findall(r"(?:^|[\s=\"'])((?:/|~/)[\w./~-]+)", command)}
    roots, found = set(), []
    for place in list(places)[:20]:
        while place and place != "/" and not os.path.isdir(place):
            place = os.path.dirname(place)
        root = git(["rev-parse", "--show-toplevel"], place, 3) if place else None
        if root:
            roots.add(root.strip())
    for root in roots:
        for row in (git(["status", "--porcelain", "-uall"], root, 5) or "").split("\n"):
            path = os.path.join(root, row[3:].split(" -> ")[-1].strip('"'))
            if os.path.splitext(path)[1] in CODE and os.path.basename(path) in command and os.path.isfile(path) \
                    and os.path.getmtime(path) >= at - 2:
                found.append(path)
    return found


def text_of(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read(200_000)
    except OSError:
        return ""


def check_for(path):
    """이 파일에 돌릴 수 있는 검사 이름. 없으면 None. 저장소 밖으로는 올라가지 않는다."""
    ext, here, base = os.path.splitext(path)[1], os.path.dirname(path), os.path.basename(path)
    root = (git(["rev-parse", "--show-toplevel"], here, 3) or "").strip() if os.path.isdir(here) else ""
    if not root:
        return None
    stem = os.path.splitext(base)[0]
    if ext == ".sh" and os.path.isfile(os.path.join(here, stem.replace(".test", "") + ".test.sh")):
        return stem.replace(".test", "") + ".test.sh"
    if ext == ".py":
        for name in (f"test_{stem}.py", f"{stem}_test.py", base if re.search(r"^test_|_test$", stem) else ""):
            if name and os.path.isfile(os.path.join(here, name)):
                return name
    folder = os.path.realpath(here)
    root = os.path.realpath(root)
    while folder.startswith(root):
        def has(*names):
            return any(os.path.exists(os.path.join(folder, n)) for n in names)
        if ext == ".go" and has("go.mod"):
            return "go test"
        if ext in NODE and has("package.json"):
            try:
                scripts = json.loads(text_of(os.path.join(folder, "package.json"))).get("scripts") or {}
            except ValueError:
                scripts = {}
            for key in scripts:
                if re.search(r"test|lint|check|build", key) and "no test specified" not in str(scripts[key]):
                    return f"npm run {key}"
        if ext == ".php" and (has("phpunit.xml", "phpunit.xml.dist", "phpstan.neon", "phpstan.neon.dist")
                              or re.search(r'"(test|phpstan|lint)"\s*:', text_of(os.path.join(folder, "composer.json")))):
            return "phpunit 이나 phpstan"
        if ext == ".py" and (has("pytest.ini", "tox.ini") or "[tool.pytest" in text_of(os.path.join(folder, "pyproject.toml"))):
            return "pytest"
        if ext in (".kt", ".java") and has("gradlew"):
            return "./gradlew test"
        if ext == ".rs" and has("Cargo.toml"):
            return "cargo test"
        m = re.search(r"(?m)^(test|check|lint):", text_of(os.path.join(folder, "Makefile")))
        if m:
            return f"make {m.group(1)}"
        if folder == root:
            break
        folder = os.path.dirname(folder)
    return None


def already(session, key):
    """같은 수정으로 이미 알렸는가. 아니면 이번 것을 적어 둔다."""
    path = os.path.join(CACHE, "stop-" + re.sub(r"[^\w-]", "", session or "none")[:80])
    if text_of(path) == key:
        return True
    os.makedirs(CACHE, exist_ok=True)
    with open(path, "w") as f:
        f.write(key)
    for name in os.listdir(CACHE):              # 30일 지난 표시는 지운다
        old = os.path.join(CACHE, name)
        if name.startswith("stop-") and time.time() - os.path.getmtime(old) > 30 * 86400:
            os.remove(old)
    return False


def unchecked(data):
    """(고친 파일, 돌릴 검사, 수정 표시) 또는 None."""
    calls, entry = turn_calls(data["transcript_path"])
    if entry.startswith("sdk"):
        return None
    last_check = max([i for i, c in enumerate(calls) if is_check(c[1], c[2])], default=-1)
    for i in range(len(calls) - 1, last_check, -1):
        at, name, args, cwd = calls[i]
        if name in ("Edit", "Write", "MultiEdit"):
            paths = [args.get("file_path") or ""]
        elif name == "Bash":
            paths = bash_edits(at, args.get("command") or "", cwd)
        else:
            continue
        for path in paths:
            if os.path.splitext(path)[1] in CODE and os.path.isfile(path):
                check = check_for(path)
                if check:
                    return path, check, f"{at}:{path}"
    return None


def main():
    data = json.load(sys.stdin)
    if data.get("stop_hook_active") or is_off("check") or ADMITS.search(data.get("last_assistant_message") or ""):
        return
    if not unchecked(data):
        return
    time.sleep(0.4)                             # 대화 기록은 조금 늦게 쓰인다. 한 번 더 읽고 정한다
    found = unchecked(data)
    if not found or already(data.get("session_id"), found[2]):
        return
    record("check", "stop", data.get("cwd") or "")
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "Stop",
        "additionalContext": f"{os.path.basename(found[0])} 을 고친 뒤에 검사를 돌린 기록이 없다. "
                             f"이 저장소에는 `{found[1]}` 가 있다. 바뀐 범위만 돌리고 결과를 답변에 붙인다. "
                             "돌릴 수 없으면 이유를 한 줄로 밝힌다.",
    }}, ensure_ascii=False))


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        record("check", "error-" + type(e).__name__, "")
