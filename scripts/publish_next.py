"""
publish_next.py — 큐에서 가장 앞선 승인 글 1편을 쓰레드에 올린다. daily-post.yml 이 매일 실행한다.

    python scripts/publish_next.py --dry-run   # 올리지 않고 점검만(토큰, 사진 주소, 글 검사)
    python scripts/publish_next.py             # 실제 게시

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
import sys

import requests

from queue_lib import POSTED, ROOT, load_queue, reply_topic
from threads_api import Threads, ThreadsError

KST = dt.timezone(dt.timedelta(hours=9))


def summary(line: str) -> None:
    print(line)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")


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
    ap.add_argument("--ref", default=os.environ.get("GITHUB_SHA", ""))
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
            post.state["media_id"] = api.post_photos(urls, post.text)  # 본문에는 주제 태그를 달지 않는다
            post.state["posted_at"] = dt.datetime.now(KST).isoformat(timespec="seconds")
            save_state(post)
            summary(f"- 본문 게시 완료: {post.state['media_id']}")
        else:
            summary(f"- 본문은 이미 게시됨({post.state['media_id']}), 남은 단계만 한다")

        if post.reply and not post.state.get("reply_id"):
            post.state["reply_id"] = api.reply(post.state["media_id"], post.reply, reply_topic(post.reply))
            save_state(post)
            summary(f"- 댓글 게시 완료: {post.state['reply_id']}")

        post.state["permalink"] = api.permalink(post.state["media_id"])
    except ThreadsError as e:
        summary(f"게시 실패: {e}")
        sys.exit(1)

    archive(post)
    (ROOT / ".last_posted").write_text(post.label(), encoding="utf-8")
    summary(f"완료: {post.state.get('permalink') or post.state['media_id']}")


if __name__ == "__main__":
    main()
