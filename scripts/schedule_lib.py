"""
schedule_lib.py — 맛집 글과 일상 대화 글의 하루 일정(KST)을 정하는 공통 함수.

사용자 지시(2026-12-03): 올라가는 시간대는 상관없다. 빠짐없이 올라가고, 몰려서 올라가지만 않으면 된다.

GitHub 예약 실행은 하루 1~2번만 몇 시간씩 늦게 들어오고 가끔 통째로 빠진다
(2026-11-25~12-03 실측: 대화 글 11/30~12/2 사흘, 맛집 글 12/1 하루가 빠졌다).
그래서 daily-post.yml 이 30분마다 예약해 두고, 들어온 실행 하나가 두 글을 함께 처리한다.
  - 맛집 글: 하루 1편(KST 날짜 기준), FOOD_START 이후.
  - 대화 글: 하루 1편, 날짜별 무작위 시각 근처(chat_post.py).
  - 두 글은 GAP 분 이상 떨어뜨린다(몰림 방지).
  - 실행 하나는 마감(시작 + 5시간)까지 기다렸다 올린다. 새벽처럼 너무 이르면 마감까지 기다린 뒤
    다음 실행을 스스로 예약해 넘긴다(chain).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KST = dt.timezone(dt.timedelta(hours=9))
GAP = 60                 # 맛집 글과 대화 글 사이 최소 간격(분)
FOOD_START = 7 * 60      # 맛집 글은 07:00 부터
DAY_END = 24 * 60
WAIT_BUDGET = 300        # 실행 하나가 기다리는 최대 시간(분). 작업 제한 6시간 안쪽


def hhmm(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def minute_on(iso: str, day: str) -> int | None:
    """기록 시각(ISO)이 그날(KST)이면 자정부터 몇 분째인지, 아니면 None."""
    if not iso:
        return None
    try:
        t = dt.datetime.fromisoformat(iso)
    except ValueError:
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=KST)
    t = t.astimezone(KST)
    return t.hour * 60 + t.minute if t.date().isoformat() == day else None


def food_minutes(day: str) -> list[int]:
    """그날 올라간 맛집 글 시각들(posted/ 와, 본문만 올라간 queue/*/state.json)."""
    out = []
    files = list((ROOT / "posted").glob("*.json")) + list((ROOT / "queue").glob("*/state.json"))
    for f in files:
        try:
            m = minute_on(json.loads(f.read_text(encoding="utf-8")).get("posted_at", ""), day)
        except (OSError, json.JSONDecodeError):
            continue
        if m is not None:
            out.append(m)
    return sorted(out)


def chat_minutes(day: str) -> list[int]:
    f = ROOT / "chat" / "posted.json"
    if not f.exists():
        return []
    log = json.loads(f.read_text(encoding="utf-8"))
    return sorted(m for e in log if (m := minute_on(e.get("posted_at", ""), day)) is not None)


def first_free(start: int, busy: list[int], gap: int = GAP, end: int = DAY_END) -> int | None:
    """start 이후로, busy 의 어느 시각과도 gap 분 이상 떨어진 가장 이른 시각. end 를 넘으면 None."""
    t = start
    for _ in range(len(busy) + 1):
        clash = [b for b in busy if abs(t - b) < gap]
        if not clash:
            return t if t < end else None
        t = max(clash) + gap
    return t if t < end and all(abs(t - b) >= gap for b in busy) else None


def food_plan(minute_now: int, budget: int, done_today: bool, chat_busy: list[int]) -> tuple[str, int]:
    """맛집 글을 언제 올릴지. ("at", 분) / ("later", 분: 이번 실행 마감 뒤) / ("done", -1) / ("late", -1)."""
    if done_today:
        return "done", -1
    t = first_free(max(minute_now, FOOD_START), chat_busy)
    if t is None:
        return "late", -1
    if t - minute_now > budget:
        return "later", t
    return "at", t


def budget_minutes(deadline: float) -> int:
    """마감(유닉스 시각)까지 남은 분. 마감이 없으면 0(기다리지 않음)."""
    return max(0, int((deadline - time.time()) // 60)) if deadline else 0


def sleep_until(day: str, minute: int) -> None:
    when = dt.datetime.fromisoformat(day).replace(hour=minute // 60, minute=minute % 60, tzinfo=KST)
    secs = (when - dt.datetime.now(KST)).total_seconds()
    if secs > 0:
        sys.stdout.flush()
        time.sleep(secs)


def set_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")
