#!/usr/bin/env python3
"""/english 매일 영어 회화의 진도 기록기.

날짜 계산·연속 출석·복습 일정은 모델이 암산하지 않고 이 스크립트가 맡는다.

  python3 tracker.py start            # 오늘 수업 시작 정보 (JSON)
  echo '{...}' | python3 tracker.py finish   # 오늘 결과 저장
  python3 tracker.py profile '{"interests": [...]}'  # 관심사 저장

데이터: ~/.claude/english-study/progress.json (ENGLISH_STUDY_FILE 로 바꿀 수 있다)
날짜 기준: 로컬 날짜. 테스트는 ENGLISH_STUDY_TODAY=YYYY-MM-DD 로 고정한다.
"""
import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

# Leitner 상자별 다음 복습까지의 일수. 맞히면 다음 상자, 틀리면 1번 상자.
INTERVALS = [1, 2, 4, 7, 15, 30]
MAX_REVIEW = 3
LEVELS = [
    (0, "Lv.1 Hello"),
    (100, "Lv.2 Small Talk"),
    (300, "Lv.3 Café Regular"),
    (600, "Lv.4 Traveler"),
    (1000, "Lv.5 Chatterbox"),
    (1600, "Lv.6 Storyteller"),
    (2500, "Lv.7 Native-ish"),
]


def data_path() -> Path:
    env = os.environ.get("ENGLISH_STUDY_FILE")
    return Path(env) if env else Path.home() / ".claude" / "english-study" / "progress.json"


def today() -> date:
    env = os.environ.get("ENGLISH_STUDY_TODAY")
    return date.fromisoformat(env) if env else date.today()


def empty() -> dict:
    return {"xp": 0, "streak": 0, "best_streak": 0, "last_date": None,
            "days": 0, "interests": [], "items": [], "history": []}


def load() -> dict:
    p = data_path()
    if not p.exists():
        return empty()
    data = json.loads(p.read_text(encoding="utf-8"))
    base = empty()
    base.update(data)
    return base


def save(data: dict) -> None:
    p = data_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def level_of(xp: int) -> dict:
    name, cur, nxt = LEVELS[0][1], LEVELS[0][0], None
    for i, (need, n) in enumerate(LEVELS):
        if xp >= need:
            name, cur = n, need
            nxt = LEVELS[i + 1][0] if i + 1 < len(LEVELS) else None
    return {"name": name, "xp_to_next": (nxt - xp) if nxt is not None else 0}


def next_streak(data: dict, t: date) -> int:
    last = data.get("last_date")
    if last is None:
        return 1
    last = date.fromisoformat(last)
    if last == t:
        return data["streak"]
    if last == t - timedelta(days=1):
        return data["streak"] + 1
    return 1


def due_items(data: dict, t: date) -> list:
    due = [it for it in data["items"] if date.fromisoformat(it["due"]) <= t]
    due.sort(key=lambda it: (it["due"], it["box"]))  # 오래 밀린 것, 약한 것부터
    return due[:MAX_REVIEW]


def cmd_start() -> dict:
    data = load()
    t = today()
    return {
        "today": t.isoformat(),
        "first_time": data["last_date"] is None,
        "already_done_today": data["last_date"] == t.isoformat(),
        "streak_if_finished": next_streak(data, t),
        "best_streak": data["best_streak"],
        "days": data["days"],
        "xp": data["xp"],
        "level": level_of(data["xp"]),
        "interests": data["interests"],
        "review": [{"ko": it["ko"], "en": it["en"], "box": it["box"]} for it in due_items(data, t)],
        "learned_total": len(data["items"]),
        "recent_situations": [h["situation"] for h in data["history"][-7:] if h.get("situation")],
    }


def cmd_finish(payload: dict) -> dict:
    data = load()
    t = today()
    before = level_of(data["xp"])["name"]

    by_en = {it["en"].strip().lower(): it for it in data["items"]}
    for r in payload.get("reviewed", []):
        it = by_en.get(r["en"].strip().lower())
        if it is None:
            continue
        it["box"] = min(it["box"] + 1, len(INTERVALS)) if r.get("ok") else 1
        it["due"] = (t + timedelta(days=INTERVALS[it["box"] - 1])).isoformat()

    added = 0
    for n in payload.get("new_items", []):
        key = n["en"].strip().lower()
        if not key or key in by_en:
            continue
        item = {"ko": n["ko"], "en": n["en"].strip(), "box": 1,
                "due": (t + timedelta(days=INTERVALS[0])).isoformat(), "added": t.isoformat()}
        data["items"].append(item)
        by_en[key] = item
        added += 1

    first_today = data["last_date"] != t.isoformat()
    data["streak"] = next_streak(data, t)
    data["best_streak"] = max(data["best_streak"], data["streak"])
    if first_today:
        data["days"] += 1
    data["last_date"] = t.isoformat()

    gained = max(0, int(payload.get("xp", 0)))
    data["xp"] += gained
    data["history"].append({"date": t.isoformat(), "situation": payload.get("situation", ""),
                            "xp": gained, "added": added})
    data["history"] = data["history"][-60:]
    save(data)

    after = level_of(data["xp"])
    return {"streak": data["streak"], "best_streak": data["best_streak"], "days": data["days"],
            "xp": data["xp"], "gained": gained, "added": added, "level": after,
            "level_up": after["name"] != before, "learned_total": len(data["items"])}


def cmd_profile(payload: dict) -> dict:
    data = load()
    if "interests" in payload:
        data["interests"] = [str(x) for x in payload["interests"]][:5]
    save(data)
    return {"interests": data["interests"]}


def main(argv: list) -> int:
    if len(argv) < 2 or argv[1] not in ("start", "finish", "profile"):
        print(__doc__, file=sys.stderr)
        return 2
    cmd = argv[1]
    if cmd == "start":
        out = cmd_start()
    else:
        raw = argv[2] if len(argv) > 2 else sys.stdin.read()
        try:
            payload = json.loads(raw or "{}")
        except json.JSONDecodeError as e:
            print(f"JSON 형식 오류: {e}", file=sys.stderr)
            return 1
        out = cmd_finish(payload) if cmd == "finish" else cmd_profile(payload)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
