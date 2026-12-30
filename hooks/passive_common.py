"""자동 동작 훅이 함께 쓰는 부품. 파이썬 3.9(/usr/bin/python3) 표준 라이브러리만 쓴다."""
import json
import os
import subprocess
import time

HOME = os.path.expanduser("~")
CLAUDE = os.environ.get("CLAUDE_PASSIVE_HOME") or os.path.join(HOME, ".claude")
CACHE = os.path.join(CLAUDE, "cache", "passive")


def lines_of(path):
    """설정 파일의 줄 목록. '#' 뒤와 빈 줄은 버린다. 파일이 없으면 빈 목록."""
    try:
        with open(path, encoding="utf-8") as f:
            rows = [line.split("#")[0].strip() for line in f]
    except OSError:
        return []
    return [r for r in rows if r]


def is_off(name):
    """~/.claude/passive-off 에 이름을 적으면 그 항목만 꺼진다."""
    return name in lines_of(os.path.join(CLAUDE, "passive-off"))


def record(item, kind, cwd):
    """울린 횟수를 세려고 남긴다. 명령 내용은 비밀이 섞일 수 있어 적지 않는다."""
    try:
        os.makedirs(CACHE, exist_ok=True)
        row = {"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "item": item, "kind": kind, "cwd": cwd}
        with open(os.path.join(CACHE, "log.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def git(args, cwd, timeout=10):
    """git 출력. 실패하면 None."""
    try:
        r = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd, timeout=timeout,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode("utf-8", "replace") if r.returncode == 0 else None


def under(path, parent):
    return path == parent or path.startswith(parent.rstrip("/") + "/")
