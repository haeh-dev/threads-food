"""
chat_post.py — 하루 한 번, 무작위 시각에 일상 대화 글(맛집·여행 질문) 1편을 올린다.
사용자 지시(2026-11-25): 매일 아무 때나 일상 대화 글 하나씩.

    python scripts/chat_post.py --check              # 목록 검사, 남은 글 수, 오늘 예정 시각
    python scripts/chat_post.py --dry-run            # 올리지 않고 오늘 고를 글·게시 시각과 토큰 점검
    python scripts/chat_post.py [--force]            # 예정 시각이 지났으면(또는 --force) 1편 게시
    python scripts/chat_post.py --deadline <유닉스시각> # 마감까지 기다렸다가 게시(daily-post.yml 이 쓴다)

일정 규칙은 schedule_lib.py 에 있다(빠짐없이, 몰리지 않게). daily-post.yml 이 맛집 글 다음 단계로 실행한다.
  - 오늘 예정 시각이 마감 안이면 그때까지 기다린다.
  - 더 멀면 지금부터 마감 안의 무작위 시각(09:00~22:00)을 고른다.
  - 09:00 까지도 마감보다 멀면(새벽) 마감까지 기다린 뒤 다음 실행에 넘긴다(chain=true 출력).
  - 예정 시각이 지났는데 아직 안 올렸으면 그날 안에 바로 올린다.
  - 어느 경우든 오늘 올라간 맛집 글과 GAP(60분) 이상 떨어뜨린다.

- 글 목록은 chat/pool.json. "approved": true 일 때만 올린다(목록 전체를 사용자에게 한 번 승인받는다).
- 그날의 예정 시각은 날짜로 정해지는 무작위 값이다(09:00~22:00).
- 하루 1편. 같은 글은 두 번 올리지 않는다. 전날과 다른 종류(맛집/여행)를 먼저 고른다.
- 링크·해시태그·이모지·주제 태그는 넣지 않는다. 기록은 chat/posted.json.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from queue_lib import HASHTAG_RE, URL_RE  # noqa: E402
from schedule_lib import (KST, budget_minutes, first_free, food_minutes, hhmm,  # noqa: E402
                          set_output, sleep_until)
from threads_api import (TEXT_LIMIT, Threads, ThreadsError, _epoch, _is_emoji, post_once,  # noqa: E402
                         threads_len)

ROOT = Path(__file__).resolve().parent.parent
POOL = ROOT / "chat" / "pool.json"
LOG = ROOT / "chat" / "posted.json"
WINDOW = (9 * 60, 22 * 60)              # 예정 시각을 고르는 시간대 09:00~22:00
KINDS = ("맛집", "여행")   # 카페는 사용자 지시(2026-11-26)로 뺐다
LOW_LEFT = 7


def summary(line: str) -> None:
    print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def target_minute(day: str) -> int:
    """날짜마다 정해지는 오늘의 게시 시각(자정부터 몇 분째인지)."""
    rnd = random.Random(hashlib.sha256(f"chat-{day}".encode()).hexdigest())
    return rnd.randrange(WINDOW[0], WINDOW[1])


def plan(day: str, minute_now: int, wait_max: int, busy: list[int] = ()) -> tuple[str, int]:
    """오늘 언제 올릴지 정한다. busy 는 오늘 올라간 맛집 글 시각들(GAP 분 이상 떨어뜨린다).
    ("at", 분) / ("wait", 분: 다음 실행을 기다림) / ("chain", 넘길 시각) / ("late", -1: 오늘은 자리가 없음)."""
    target = target_minute(day)
    if minute_now >= target:
        cand = minute_now
    elif target - minute_now <= wait_max:
        cand = target
    elif not wait_max:
        return "wait", target
    else:
        lo, hi = max(minute_now, WINDOW[0]), min(minute_now + wait_max, WINDOW[1])
        if lo > hi:
            return "chain", minute_now + wait_max
        cand = random.Random(f"chat-early-{day}-{minute_now}").randint(lo, hi)
    t = first_free(cand, list(busy))
    if t is None:
        return "late", -1
    if t - minute_now > wait_max:
        return ("chain", minute_now + wait_max) if wait_max else ("wait", t)
    return "at", t


def item_errors(it: dict) -> list[str]:
    errs = []
    text = (it.get("text") or "").strip()
    if not it.get("id"):
        errs.append("id 가 없다")
    if it.get("kind") not in KINDS:
        errs.append(f"kind 는 {'/'.join(KINDS)} 중 하나다")
    if not text:
        errs.append("text 가 비어 있다")
    if threads_len(text) > TEXT_LIMIT:
        errs.append(f"{threads_len(text)}자다(최대 {TEXT_LIMIT})")
    if URL_RE.search(text):
        errs.append("링크를 넣지 않는다")
    if HASHTAG_RE.search(text):
        errs.append("해시태그를 넣지 않는다(첫 해시태그가 주제로 잡힌다)")
    if any(_is_emoji(ch) for ch in text):
        errs.append("이모지를 넣지 않는다")
    return errs


def load() -> tuple[dict, list[dict]]:
    pool = json.loads(POOL.read_text(encoding="utf-8")) if POOL.exists() else {"approved": False, "items": []}
    log = json.loads(LOG.read_text(encoding="utf-8")) if LOG.exists() else []
    return pool, log


def check_pool(pool: dict) -> list[str]:
    errs, seen = [], set()
    for it in pool.get("items", []):
        if it.get("id") in seen:
            errs.append(f"{it.get('id')}: id 가 겹친다")
        seen.add(it.get("id"))
        errs += [f"{it.get('id')}: {e}" for e in item_errors(it)]
    return errs


def pick(pool: dict, log: list[dict], day: str) -> tuple[dict | None, list[dict]]:
    used = {e.get("id") for e in log}
    left = [it for it in pool.get("items", []) if it.get("id") not in used]
    last_kind = log[-1].get("kind") if log else None
    cands = [it for it in left if it.get("kind") != last_kind] or left
    if not cands:
        return None, left
    return random.Random(f"pick-{day}").choice(cands), left


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="목록 검사와 남은 글 수만 보여 준다")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="예정 시각을 무시하고 지금 올린다")
    ap.add_argument("--now", help="시험용 현재 시각(KST, 예: 2026-11-26T15:00)")
    ap.add_argument("--wait-max", type=int, default=0, help="최대 몇 분 기다릴지(기본 0: 기다리지 않음)")
    ap.add_argument("--deadline", type=float, default=0, help="이 유닉스 시각까지 기다릴 수 있다(--wait-max 대신)")
    a = ap.parse_args()

    now = dt.datetime.fromisoformat(a.now).replace(tzinfo=KST) if a.now else dt.datetime.now(KST)
    day = now.date().isoformat()
    pool, log = load()
    errs = check_pool(pool)
    target = target_minute(day)

    if a.check:
        used = {e.get("id") for e in log}
        left = [it for it in pool.get("items", []) if it.get("id") not in used]
        by_kind = {k: sum(1 for it in left if it.get("kind") == k) for k in KINDS}
        print(f"목록 승인: {'예' if pool.get('approved') else '아니오'} / 전체 {len(pool.get('items', []))}편 / "
              f"남은 글 {len(left)}편 ({', '.join(f'{k} {v}' for k, v in by_kind.items())}) / 올린 글 {len(log)}편")
        print(f"오늘({day}) 예정 시각 {hhmm(target)} KST (실행이 늦게 들어오면 그 실행에서 다시 정한다)")
        for e in errs:
            print(f"  ! {e}")
        sys.exit(1 if errs else 0)

    if any((e.get("posted_at") or "").startswith(day) for e in log):
        summary(f"오늘({day}) 대화 글은 이미 올렸다.")
        return
    if not pool.get("approved"):
        summary("대화 글 목록(chat/pool.json)이 아직 승인되지 않아 올리지 않는다.")
        return
    if errs:
        summary("대화 글 목록에 오류가 있어 멈춘다:")
        for e in errs:
            summary(f"- {e}")
        sys.exit(1)

    minute_now = now.hour * 60 + now.minute
    wait_max = budget_minutes(a.deadline) if a.deadline else a.wait_max
    when = minute_now
    if not a.force:
        busy = food_minutes(day)
        kind, when = plan(day, minute_now, wait_max, busy)
        if kind == "late":
            summary(f"오늘 남은 시간에 맛집 글({', '.join(map(hhmm, busy))})과 간격을 둘 자리가 없다. 오늘은 넘긴다.")
            return
        if kind == "wait":
            summary(f"오늘 올릴 시각은 {hhmm(when)} KST, 아직 {hhmm(minute_now)} 이라 다음 실행을 기다린다.")
            if not a.dry_run:
                return
        elif kind == "chain":
            summary(f"지금 {hhmm(minute_now)} 은 너무 일러서 {hhmm(when)} 까지 기다린 뒤 다음 실행에 넘긴다.")
            if a.dry_run:
                return
            sleep_until(day, when)
            set_output("chain", "true")
            return
        elif when > minute_now:
            summary(f"{hhmm(when)} KST 에 올린다(지금 {hhmm(minute_now)}"
                    + (f", 맛집 글 {', '.join(map(hhmm, busy))}" if busy else "") + ").")

    if when > minute_now and not a.dry_run:
        sleep_until(day, when)
        now = dt.datetime.now(KST)
        if now.date().isoformat() != day:
            summary("기다리는 사이 날짜가 바뀌어 올리지 않는다.")
            return

    item, left = pick(pool, log, day)
    if not item:
        summary("::warning::대화 글이 다 떨어졌다. chat/pool.json 에 새 글을 채워야 한다.")
        return
    summary(f"오늘의 대화 글({item['kind']}, {item['id']}): {item['text']}")

    token = os.environ.get("THREADS_ACCESS_TOKEN", "")
    if a.dry_run:
        try:
            me = Threads(token).me()
            summary(f"- Threads 토큰 OK: @{me.get('username')}")
        except ThreadsError as e:
            summary(f"- Threads 토큰 실패: {e}")
            sys.exit(1)
        summary("점검 모드라 올리지 않았다.")
        return

    api = Threads(token)
    try:
        # 같은 글이 이미 올라가 있으면(실행이 끊겨 기록만 빠진 경우) 다시 올리지 않는다. 오류가 나면 확인 후 한 번 더.
        media_id, found = post_once(lambda: api.find_recent_post(item["text"]),
                                    lambda: api.post_text(item["text"]), summary)
        permalink = api.permalink(media_id)
    except ThreadsError as e:
        summary(f"게시 실패: {e}")
        sys.exit(1)
    if found:
        summary(f"같은 글이 이미 올라가 있어 다시 올리지 않고 기록만 남긴다: {media_id}")
        e = _epoch(found.get("timestamp", ""))
        if e:
            now = dt.datetime.fromtimestamp(e, KST)
    log.append({"id": item["id"], "kind": item["kind"], "text": item["text"], "media_id": media_id,
                "permalink": permalink, "posted_at": now.isoformat(timespec="seconds")})
    LOG.parent.mkdir(exist_ok=True)
    LOG.write_text(json.dumps(log, ensure_ascii=False, indent=2), encoding="utf-8")
    summary(f"게시 완료: {permalink or media_id}")
    remaining = len(left) - 1
    if remaining <= LOW_LEFT:
        summary(f"::warning::남은 대화 글이 {remaining}편이다. chat/pool.json 에 새 글을 채워야 한다.")


if __name__ == "__main__":
    main()
