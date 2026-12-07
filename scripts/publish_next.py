"""
publish_next.py — 큐에서 가장 앞선 승인 글 1편을 쓰레드에 올린다. daily-post.yml 이 매일 실행한다.

    python scripts/publish_next.py --dry-run   # 올리지 않고 점검만(토큰, 사진 주소, 글 검사)
    python scripts/publish_next.py             # 지금 바로 1편 게시("바로 올려줘"일 때, 수동 실행)
    python scripts/publish_next.py --auto --deadline <유닉스시각>   # 예약 실행: 일정 규칙에 맞춰 게시

--auto 일정 규칙(schedule_lib.py): 오늘(KST) 맛집 글이 이미 올라갔으면 건너뛴다(하루 1편).
07:00 이후, 오늘 올라간 대화 글과 60분 이상 떨어진 시각에 올린다. 마감 안이면 기다렸다 올리고, 아니면 다음 실행에 넘긴다.

사진 주소는 https://raw.githubusercontent.com/{저장소}/{커밋}/queue/{번호}/{파일} 이다.
커밋 SHA 를 박아 두므로 캐시 때문에 엉뚱한 사진이 올라갈 일이 없다.

중간에 실패해도 같은 글이 두 번 올라가지 않게, 단계마다 queue/{번호}/state.json 에 기록한다.
  - 본문 게시 성공 → media_id 기록
  - 댓글 게시 성공 → reply_id 기록
다음 실행은 기록된 단계를 건너뛰고 남은 단계만 한다. 워크플로는 실패해도 이 기록을 커밋한다.

모두 끝나면 글을 posted/{번호}.json 으로 옮기고 queue/{번호}/ 사진은 지운다.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import subprocess
import sys

import requests

from queue_lib import POSTED, ROOT, load_queue, reply_topic
from schedule_lib import KST, budget_minutes, chat_minutes, food_minutes, food_plan, hhmm, sleep_until
from threads_api import Threads, ThreadsError, _epoch, post_once


def kst_iso(api_ts: str) -> str:
    """API 시각을 KST ISO 문자열로. 못 읽으면 빈 문자열."""
    e = _epoch(api_ts)
    return dt.datetime.fromtimestamp(e, KST).isoformat(timespec="seconds") if e else ""


def summary(line: str) -> None:
    print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def checked_out_sha() -> str:
    """사진 주소에 박을 커밋. 워크플로가 최신 main 을 받으므로 GITHUB_SHA(요청 시점 커밋)가 아니라
    실제로 받은 커밋을 쓴다. 그 사이 추가된 글의 사진은 GITHUB_SHA 에 없다."""
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, check=True)
        return out.stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return os.environ.get("GITHUB_SHA", "")


def image_urls(post, repo: str, ref: str) -> list[str]:
    return [f"https://raw.githubusercontent.com/{repo}/{ref}/queue/{post.id}/{name}" for name in post.images]


def save_state(post) -> None:
    (post.dir / "state.json").write_text(json.dumps(post.state, ensure_ascii=False, indent=2), encoding="utf-8")


def check_token(token: str) -> bool:
    """토큰으로 내 계정을 조회해 본다. 점검 모드에서 큐가 비어 있어도 실행한다."""
    if not token:
        summary("- Threads 토큰 없음(THREADS_ACCESS_TOKEN 시크릿을 등록할 것)")
        return False
    try:
        me = Threads(token).me()
    except ThreadsError as e:
        summary(f"- Threads 토큰 실패: {e}")
        return False
    summary(f"- Threads 토큰 OK: @{me.get('username')}")
    return True


def archive(post) -> None:
    POSTED.mkdir(exist_ok=True)
    record = dict(post.data)
    record.update(post.state)
    record["id"] = post.id
    (POSTED / f"{post.id}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    shutil.rmtree(post.dir)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    ap.add_argument("--ref", default=checked_out_sha())
    ap.add_argument("--auto", action="store_true", help="예약 실행: 하루 1편·간격 규칙에 맞춰 올린다")
    ap.add_argument("--deadline", type=float, default=0, help="--auto 에서 이 유닉스 시각까지 기다릴 수 있다")
    a = ap.parse_args()

    posts = load_queue()
    approved = [p for p in posts if p.approved]
    today = dt.datetime.now(KST).date()
    # 날짜 형식이 틀린 글은 건너뛰지 않고 아래 오류 검사에서 멈추게 한다.
    ready = [p for p in approved if p.errors or p.due(today)]
    for p in approved:
        if p not in ready:
            summary(f"예약일({p.not_before}) 전이라 건너뛴다: {p.label()}")
    token = os.environ.get("THREADS_ACCESS_TOKEN", "")
    if not ready:
        summary(f"게시할 글이 없다(큐 {len(posts)}편, 오늘 올릴 글 0편). 오늘은 건너뛴다.")
        if a.dry_run:
            sys.exit(0 if check_token(token) else 1)
        return

    post = ready[0]
    if post.errors:
        summary(f"맨 앞 글 {post.label()} 에 오류가 있어 멈춘다:")
        for e in post.errors:
            summary(f"- {e}")
        sys.exit(1)

    if not a.repo or not a.ref:
        sys.exit("--repo / --ref 가 필요하다(Actions 에서는 자동으로 채워진다).")
    urls = image_urls(post, a.repo, a.ref)

    summary(f"오늘의 글: {post.label()} / 사진 {len(urls)}장 / 남은 승인 글 {len(approved) - 1}편")

    # 예약 실행: 하루 1편, 대화 글과 간격. 본문이 이미 올라간 글(댓글 재시도)은 규칙과 상관없이 마저 끝낸다.
    if a.auto and not post.state.get("media_id"):
        now = dt.datetime.now(KST)
        day, minute_now = now.date().isoformat(), now.hour * 60 + now.minute
        chats = chat_minutes(day)
        kind, t = food_plan(minute_now, budget_minutes(a.deadline), bool(food_minutes(day)), chats)
        if kind == "done":
            summary(f"오늘({day}) 맛집 글은 이미 올렸다. 이 글은 다음 날 올린다(하루 1편).")
        elif kind == "late":
            summary(f"오늘 남은 시간에 대화 글({', '.join(map(hhmm, chats))})과 간격을 둘 자리가 없다. 다음 날 올린다.")
        elif kind == "later":
            summary(f"{hhmm(t)} KST 이후에 올릴 수 있는데 이번 실행 마감 뒤라 다음 실행에 넘긴다.")
        elif t > minute_now:
            summary(f"{hhmm(t)} KST 에 올린다(지금 {hhmm(minute_now)}"
                    + (f", 대화 글 {', '.join(map(hhmm, chats))}" if chats else "") + ").")
        if kind != "at" and not a.dry_run:
            return
        if kind == "at" and t > minute_now and not a.dry_run:
            sleep_until(day, t)

    if a.dry_run:
        ok = True
        for u in urls:
            try:
                r = requests.head(u, timeout=15, allow_redirects=True)
                ctype = r.headers.get("Content-Type", "")
                good = r.status_code == 200 and ctype.startswith("image/")
            except requests.RequestException as e:
                good, ctype = False, str(e)
            ok &= good
            summary(f"- 사진 {'OK' if good else '실패'}: {u.rsplit('/', 1)[-1]} ({ctype})")
        ok &= check_token(token)
        summary("점검 통과" if ok else "점검에서 문제가 나왔다")
        sys.exit(0 if ok else 1)

    api = Threads(token)
    try:
        if not post.state.get("media_id"):
            # 본문에는 주제 태그를 달지 않는다. 같은 본문이 이미 올라가 있으면(실행이 끊겨 기록만 빠진 경우) 다시 올리지 않는다.
            media_id, found = post_once(lambda: api.find_recent_post(post.text),
                                        lambda: api.post_photos(urls, post.text), summary)
            post.state["media_id"] = media_id
            post.state["posted_at"] = (kst_iso(found.get("timestamp", "")) if found else "") \
                or dt.datetime.now(KST).isoformat(timespec="seconds")
            save_state(post)
            summary(f"- 본문 {'은 이미 올라가 있어 다시 올리지 않음' if found else '게시 완료'}: {media_id}")
        else:
            summary(f"- 본문은 이미 게시됨({post.state['media_id']}), 남은 단계만 한다")

        if post.reply and not post.state.get("reply_id"):
            mid = post.state["media_id"]
            reply_id, found = post_once(lambda: api.find_my_reply(mid, post.reply),
                                        lambda: api.reply(mid, post.reply, reply_topic(post.reply)), summary)
            post.state["reply_id"] = reply_id
            save_state(post)
            summary(f"- 댓글 {'은 이미 달려 있어 다시 달지 않음' if found else '게시 완료'}: {reply_id}")

        post.state["permalink"] = api.permalink(post.state["media_id"])
    except ThreadsError as e:
        summary(f"게시 실패: {e}")
        sys.exit(1)

    archive(post)
    (ROOT / ".last_posted").write_text(post.label(), encoding="utf-8")
    summary(f"완료: {post.state.get('permalink') or post.state['media_id']}")


if __name__ == "__main__":
    main()
