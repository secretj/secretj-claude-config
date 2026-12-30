#!/bin/bash
# PostToolUse 훅 - PR 을 게시했거나 브랜치에 푸시한 직후, 화면 테스트 댓글 규칙을 수행하라고 모델에 알린다.
#
# 왜 훅인가 - CLAUDE.md 의 "PR 을 올리면 댓글을 갱신하라"는 권고라서 긴 세션에서 빠진다.
# 훅은 명령이 실행될 때마다 결정적으로 알린다. 테스트 케이스 작성과 댓글 등록은 모델이 한다.
#
# 대상 명령: gh pr create, gh pr ready, git push
# 대상 디렉터리: guard.py 와 같은 설정을 쓴다 (CLAUDE_GIT_GATE_DIRS 또는 ~/.claude/git-gate-dirs).
# 비어 있으면 아무것도 하지 않는다.
exec /usr/bin/python3 -c '
import json, os, re, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
cmd = (d.get("tool_input") or {}).get("command") or ""
if not re.search(r"\bgh\s+pr\s+(create|ready)\b|\bgit\s+(-C\s+\S+\s+)?push\b", cmd):
    sys.exit(0)
dirs = [x for x in os.environ.get("CLAUDE_GIT_GATE_DIRS", "").split(":") if x]
conf = os.environ.get("CLAUDE_GIT_GATE_CONFIG", os.path.expanduser("~/.claude/git-gate-dirs"))
if not dirs and os.path.isfile(conf):
    dirs = [l.split("#")[0].strip() for l in open(conf)]
skip = [os.path.realpath(os.path.expanduser(x[1:].strip())) for x in dirs if x.startswith("!")]
dirs = [os.path.realpath(os.path.expanduser(x)) for x in dirs if x and not x.startswith("!")]
cwd = os.path.realpath(d.get("cwd") or os.getcwd())
rest = cmd
for x in skip:
    rest = rest.replace(x, "")  # 다른 폴더에서 예외 폴더 경로를 적어 실행한 명령
hit = any(cwd == x or cwd.startswith(x + os.sep) or x in rest for x in dirs)
if not hit or any(cwd == x or cwd.startswith(x + os.sep) for x in skip):
    sys.exit(0)
msg = ("PR 을 게시했거나 원격 브랜치에 푸시했다. 워크스페이스 CLAUDE.local.md 의 "
       "\"PR 화면 테스트 댓글\" 규칙을 지금 수행한다. 기능 변화가 없으면 건너뛰고 그 이유를 한 줄로 알린다.")
print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": msg}}, ensure_ascii=False))
'
