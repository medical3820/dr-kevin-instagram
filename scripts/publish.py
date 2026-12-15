#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Instagram 캐러셀 발행 스크립트 (Instagram API with Instagram Login)

흐름:
  1) posts/<folder>/post.json 을 읽는다
  2) 이미지 6장의 공개 URL이 실제로 열리는지 먼저 확인한다
  3) 자식 컨테이너 N개 생성 (is_carousel_item=true, alt_text 포함)
  4) 부모 캐러셀 컨테이너 생성 (media_type=CAROUSEL, caption)
  5) 컨테이너 상태가 FINISHED 될 때까지 폴링
  6) media_publish
  7) 첫 댓글 작성
  8) queue.txt -> published.txt 이동

릴스(post.json 에 "video" 가 있으면):
  영상·커버 URL 확인 -> REELS 컨테이너(video_url) -> 폴링(최대 10분)
  -> 인스타 처리 ERROR 가 나면 90초 뒤 같은 video_url 로 새 컨테이너 2번 더 -> 그래도 안 되면 직접 업로드(resumable)
  -> 이후 발행·첫 댓글·기록은 캐러셀과 동일

필요 환경변수:
  IG_USER_ID        Instagram 사용자 ID (비밀 아님)
  IG_ACCESS_TOKEN   액세스 토큰 (비밀)
  RAW_BASE          이미지 공개 URL 접두사
                    예) https://raw.githubusercontent.com/<owner>/<repo>/main
  IG_API_VERSION    (선택) 기본 v23.0. 버전 오류가 나면 자동으로 무버전 재시도.
  DRY_RUN           (선택) "1" 이면 실제 발행 없이 URL 확인까지만 수행
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
import urllib.error

GRAPH = "https://graph.instagram.com"
DEFAULT_VERSION = os.environ.get("IG_API_VERSION", "v23.0")

IG_USER_ID = os.environ.get("IG_USER_ID", "").strip()
TOKEN = os.environ.get("IG_ACCESS_TOKEN", "").strip()
RAW_BASE = os.environ.get("RAW_BASE", "").strip().rstrip("/")
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# QUEUE_FILE: 캐러셀은 queue.txt, 한 장짜리는 queue_single.txt (워크플로가 지정)
QUEUE = os.path.join(ROOT, os.environ.get("QUEUE_FILE", "queue.txt").strip() or "queue.txt")
PUBLISHED = os.path.join(ROOT, "published.txt")


def die(msg):
    print("ERROR: " + msg, file=sys.stderr)
    sys.exit(1)


def _request(method, path, params, use_version=True):
    """graph.instagram.com 호출. 토큰은 항상 본문/쿼리로만 보낸다."""
    base = "%s/%s" % (GRAPH, DEFAULT_VERSION) if use_version else GRAPH
    url = "%s/%s" % (base, path.lstrip("/"))
    data = dict(params)
    data["access_token"] = TOKEN
    encoded = urllib.parse.urlencode(data).encode("utf-8")

    if method == "GET":
        req = urllib.request.Request(url + "?" + encoded.decode("utf-8"), method="GET")
        body = None
    else:
        req = urllib.request.Request(url, data=encoded, method="POST")
        body = encoded

    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        # 버전이 유효하지 않다는 응답이면 무버전으로 한 번 더
        if use_version and ("Unsupported" in raw or "version" in raw.lower()):
            return _request(method, path, params, use_version=False)
        # 토큰 값이 에러 메시지에 섞여 나오는 일이 없도록 마스킹
        raw = raw.replace(TOKEN, "***TOKEN***") if TOKEN else raw
        die("%s %s -> HTTP %s\n%s" % (method, path, e.code, raw))


def check_url(url):
    """URL 이 열리는지 확인. raw.githubusercontent.com 은 큰 파일의 첫 요청이 가끔 30초 넘게 걸려
    (2026-11-13 OY_basics_part1 가 두 번 실패) 시간을 늘리고 3번까지 다시 시도한다.
    HEAD 가 안 되면 첫 1바이트만 받는 GET 으로 확인한다."""
    last = ""
    for attempt in range(3):
        for method in ("HEAD", "GET"):
            headers = {"Range": "bytes=0-0"} if method == "GET" else {}
            req = urllib.request.Request(url, method=method, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    ctype = resp.headers.get("Content-Type", "")
                    length = int(resp.headers.get("Content-Length") or 0)
                    crange = resp.headers.get("Content-Range", "")
                    if method == "GET" and "/" in crange:
                        try:
                            length = int(crange.rsplit("/", 1)[1])
                        except ValueError:
                            pass
                    if resp.status in (200, 206):
                        return True, ctype, length
                    last = "HTTP %s" % resp.status
            except Exception as e:
                last = str(e)
        if attempt < 2:
            print("  URL 확인 재시도 %d/2 (%s)" % (attempt + 1, last))
            time.sleep(10)
    return False, last, 0


# --- 발행 요일 게이트 (2026-10-05) -----------------------------------------
# 캐러셀을 주 4회 → 주 2회로 줄였다. 워크플로 파일(.github/workflows/publish.yml)은
# 원격 도구로 수정할 수 없어 크론(일·화·목·토 16:00 UTC)은 그대로 두고, 여기서
# 예약 실행 중 화·토(UTC)만 발행한다 = 한국 수·일 새벽.
#  · 수동 실행(workflow_dispatch)과 한 장짜리 대기열(queue_single.txt)에는 적용하지 않는다.
#  · 나중에 publish.yml 크론을 직접 바꾸면 OLD_CRON과 달라지므로 이 게이트는 저절로 꺼진다.
OLD_CRON = "0 16 * * 0,2,4,6"
CAROUSEL_DAYS_UTC = {1, 5}   # 월=0, 화=1, … 토=5


def schedule_gate():
    if os.environ.get("GITHUB_EVENT_NAME", "") != "schedule":
        return
    if os.path.basename(QUEUE) != "queue.txt":
        return
    cron = ""
    ev = os.environ.get("GITHUB_EVENT_PATH", "")
    if ev and os.path.exists(ev):
        try:
            cron = (json.load(open(ev, encoding="utf-8")).get("schedule") or "").strip()
        except Exception:
            cron = ""
    if cron and cron != OLD_CRON:
        return
    # 예약 실행이 몇 시간 밀려도 요일 판단이 바뀌지 않도록 6시간 당겨서 본다
    wd = time.gmtime(time.time() - 6 * 3600).tm_wday
    if wd in CAROUSEL_DAYS_UTC:
        return
    msg = "주 2회 운영(화·토 UTC) — 오늘(%s요일 UTC)은 캐러셀을 발행하지 않고 건너뜁니다." % "월화수목금토일"[wd]
    print(msg)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### 건너뜀\n\n%s\n" % msg)
    sys.exit(0)


def wait_finished(container_id, attempts=30, interval=5, fatal=True):
    """컨테이너가 FINISHED 될 때까지 폴링. fatal=False 면 실패 시 die 대신 상태 문자열을 돌려준다."""
    for _ in range(attempts):
        st = _request("GET", container_id, {"fields": "status_code,status"})
        code = st.get("status_code")
        print("  상태: %s" % code)
        if code == "FINISHED":
            return None
        if code == "ERROR":
            if fatal:
                die("컨테이너 처리 실패: %s" % st.get("status"))
            return "ERROR: %s" % st.get("status")
        time.sleep(interval)
    msg = "컨테이너가 FINISHED 되지 않았습니다 (%d초 초과)." % (attempts * interval)
    if fatal:
        die(msg)
    return msg


def reel_container(folder, post):
    """릴스 컨테이너를 만들고 FINISHED 까지 기다린 뒤 id 를 돌려준다."""
    video_path = os.path.join(ROOT, "posts", folder, post["video"])
    if not os.path.exists(video_path):
        die("영상 파일이 없습니다: %s" % video_path)
    video_url = "%s/posts/%s/%s" % (RAW_BASE, folder, post["video"])
    cover = (post.get("cover") or "").strip()
    cover_url = "%s/posts/%s/%s" % (RAW_BASE, folder, cover) if cover else ""

    # --- 1. URL 사전 확인 ----------------------------------------------------
    problems = []
    for name, url, limit in ((post["video"], video_url, 300), (cover, cover_url, 8)):
        if not url:
            continue
        ok, info, length = check_url(url)
        mb = length / 1024.0 / 1024.0
        print("  %-10s %s  (%s, %.2fMB)" % (name, "OK " if ok else "FAIL", info, mb))
        if not ok:
            problems.append("%s 열리지 않음: %s" % (name, info))
        elif mb > limit:
            problems.append("%s %dMB 초과 (%.2fMB)" % (name, limit, mb))
    if problems:
        die("릴스 사전 확인 실패:\n  - " + "\n  - ".join(problems))

    if DRY_RUN:
        print("\nDRY_RUN=1 이므로 여기서 중단합니다. 영상·커버 URL은 모두 정상입니다.")
        sys.exit(0)

    base = {
        "media_type": "REELS",
        "caption": post["caption"],
        "share_to_feed": "true" if post.get("share_to_feed", True) else "false",
    }
    if cover_url:
        base["cover_url"] = cover_url
    elif post.get("thumb_offset") is not None:
        base["thumb_offset"] = str(int(post["thumb_offset"]))

    if post.get("is_ai_generated"):
        base["is_ai_generated"] = "true"

    # 시험용 릴스(Trial Reels): 팔로워에게는 안 보이고 비팔로워에게만 노출 (post.json "trial": "MANUAL" | "SS_PERFORMANCE")
    #  MANUAL = 시험으로만 두고 앱에서 직접 정식 전환 / SS_PERFORMANCE = 성과가 좋으면 자동으로 팔로워에게도 공개
    #  거부되면 일반 릴스로 바꿔 올리지 않는다(팔로워에게 뜻밖에 노출되는 것을 막기 위해 그대로 실패 처리).
    trial = str(post.get("trial") or "").strip().upper()
    if trial:
        if trial not in ("MANUAL", "SS_PERFORMANCE"):
            die("trial 값은 MANUAL 또는 SS_PERFORMANCE 여야 합니다: %s" % trial)
        base["trial_params"] = json.dumps({"graduation_strategy": trial})
        print("  시험용 릴스(비팔로워 전용) · graduation_strategy=%s" % trial)

    # --- 2. video_url 로 컨테이너 --------------------------------------------
    try:
        cid = _request("POST", "%s/media" % IG_USER_ID, dict(base, video_url=video_url))["id"]
    except SystemExit:
        if "is_ai_generated" not in base:
            raise
        # AI 라벨 파라미터를 거부하면 라벨 없이 한 번 더 — 발행 뒤 앱에서 직접 붙이도록 요약에 남긴다
        del base["is_ai_generated"]
        print("경고: is_ai_generated 거부됨 — 라벨 없이 진행합니다. 발행 후 앱에서 AI 라벨을 붙이세요.")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a", encoding="utf-8") as f:
                f.write("- **AI 라벨 자동 설정 실패 → 앱에서 직접 붙이세요**\n")
        cid = _request("POST", "%s/media" % IG_USER_ID, dict(base, video_url=video_url))["id"]
    print("  릴스 컨테이너 %s <- video_url" % cid)
    err = wait_finished(cid, attempts=60, interval=10, fatal=False)
    if err is None:
        return cid
    # --- 3. 같은 video_url 로 새 컨테이너 재시도 ------------------------------
    # 2026-12-15 CR37: 인스타 쪽 처리 오류(ERROR)는 일시적이었다(같은 파일이 수동 재실행에서 바로 성공).
    # graph.instagram.com 은 upload_type=resumable 을 받지 않아("video_url is required") 직접 업로드는
    # 이 경로에서 성공한 적이 없다 → 잠시 기다렸다 새 컨테이너를 만드는 것을 먼저 2번 시도한다.
    for attempt in (1, 2):
        print("  video_url 방식 실패 (%s) — 90초 뒤 새 컨테이너로 재시도 %d/2" % (err, attempt))
        time.sleep(90)
        cid = _request("POST", "%s/media" % IG_USER_ID, dict(base, video_url=video_url))["id"]
        print("  릴스 컨테이너 %s <- video_url (재시도 %d)" % (cid, attempt))
        err = wait_finished(cid, attempts=60, interval=10, fatal=False)
        if err is None:
            return cid
    print("  video_url 재시도도 실패 (%s) — 마지막으로 파일 직접 업로드를 시도합니다." % err)

    # --- 4. 직접 업로드 (resumable, 마지막 수단) --------------------------------
    r = _request("POST", "%s/media" % IG_USER_ID, dict(base, upload_type="resumable"))
    cid = r["id"]
    uri = r.get("uri") or "https://rupload.facebook.com/ig-api-upload/%s/%s" % (DEFAULT_VERSION, cid)
    data = open(video_path, "rb").read()
    req = urllib.request.Request(uri, data=data, method="POST", headers={
        "Authorization": "OAuth " + TOKEN,
        "offset": "0",
        "file_size": str(len(data)),
    })
    try:
        with urllib.request.urlopen(req, timeout=600) as resp:
            print("  업로드 응답: %s" % resp.read().decode("utf-8", "replace")[:200])
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace").replace(TOKEN, "***TOKEN***")
        die("영상 직접 업로드 실패 -> HTTP %s\n%s" % (e.code, raw))
    print("  릴스 컨테이너 %s <- 직접 업로드 (%.2fMB)" % (cid, len(data) / 1024.0 / 1024.0))
    wait_finished(cid, attempts=60, interval=10)
    return cid


def due(folder):
    """RESPECT_PUBLISH_AT=1(릴스 예약 실행)일 때: post.json 의 publish_at 이 지났는지.
    publish_at 이 없으면 예약 대상이 아니므로 False."""
    import datetime
    try:
        post = json.load(open(os.path.join(ROOT, "posts", folder, "post.json"), encoding="utf-8"))
    except Exception:
        return False
    at = (post.get("publish_at") or "").strip()
    if not at:
        return False
    try:
        when = datetime.datetime.fromisoformat(at)
    except ValueError:
        die("%s publish_at 형식 오류: %s (예: 2026-10-10T22:00+09:00)" % (folder, at))
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=9)))  # 시간대 없으면 KST
    now = datetime.datetime.now(datetime.timezone.utc)
    print("  %s publish_at=%s → %s" % (folder, at, "발행 시각 지남" if when <= now else "대기"))
    return when <= now


def pick_folder():
    if len(sys.argv) > 1 and sys.argv[1].strip():
        return sys.argv[1].strip()
    respect_at = os.environ.get("RESPECT_PUBLISH_AT", "") == "1"
    done = set()
    if os.path.exists(PUBLISHED):
        for line in open(PUBLISHED, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#"):
                done.add(line.split()[0])
    for line in open(QUEUE, encoding="utf-8"):
        line = line.strip()
        if line and not line.startswith("#") and line not in done:
            if respect_at and not due(line):
                continue
            return line
    if os.environ.get("EMPTY_OK", "") == "1":
        # 한 장짜리 대기열은 비어 있는 게 정상일 수 있다 — 실패 메일을 보내지 않고 조용히 종료
        print("대기열(%s)에 지금 발행할 항목이 없어 이번 회차는 건너뜁니다." % os.path.basename(QUEUE))
        sys.exit(0)
    die("발행 대기열이 비었습니다. %s를 확인하세요." % os.path.basename(QUEUE))


def image_container(folder, post):
    """캐러셀/단일 이미지 컨테이너를 만들고 FINISHED 까지 기다린 뒤 id 를 돌려준다. DRY_RUN 이면 None."""
    slides = post["slides"]
    single = len(slides) == 1
    if not (1 <= len(slides) <= 10):
        die("이미지는 1~10장이어야 합니다. 현재 %d장." % len(slides))

    print("발행 대상: %s (%d장, %s)" % (folder, len(slides), "단일 이미지" if single else "캐러셀"))

    # --- 1. 이미지 URL 사전 확인 --------------------------------------------
    urls = []
    problems = []
    for s in slides:
        url = "%s/posts/%s/%s" % (RAW_BASE, folder, s["file"])
        ok, info, length = check_url(url)
        mb = length / 1024.0 / 1024.0
        print("  %-10s %s  (%s, %.2fMB)" % (s["file"], "OK " if ok else "FAIL", info, mb))
        if not ok:
            problems.append("%s 열리지 않음: %s" % (s["file"], info))
        elif length > 8 * 1024 * 1024:
            problems.append("%s 8MB 초과 (%.2fMB)" % (s["file"], mb))
        urls.append(url)
    if problems:
        die("이미지 사전 확인 실패:\n  - " + "\n  - ".join(problems))

    if DRY_RUN:
        print("\nDRY_RUN=1 이므로 여기서 중단합니다. 이미지 URL은 모두 정상입니다.")
        return

    if single:
        # --- 2'. 단일 이미지 컨테이너 --------------------------------------------
        params = {"image_url": urls[0], "caption": post["caption"]}
        alt = (slides[0].get("alt_text") or "").strip()
        if alt:
            params["alt_text"] = alt
        r = _request("POST", "%s/media" % IG_USER_ID, params)
        container_id = r["id"]
        print("  이미지 컨테이너 %s <- %s" % (container_id, slides[0]["file"]))
    else:
        # --- 2. 자식 컨테이너 ------------------------------------------------
        children = []
        for s, url in zip(slides, urls):
            params = {"image_url": url, "is_carousel_item": "true"}
            alt = (s.get("alt_text") or "").strip()
            if alt:
                params["alt_text"] = alt
            r = _request("POST", "%s/media" % IG_USER_ID, params)
            children.append(r["id"])
            print("  자식 컨테이너 %s <- %s" % (r["id"], s["file"]))

        # --- 3. 부모 캐러셀 --------------------------------------------------
        parent = _request("POST", "%s/media" % IG_USER_ID, {
            "media_type": "CAROUSEL",
            "children": ",".join(children),
            "caption": post["caption"],
        })
        container_id = parent["id"]
        print("  캐러셀 컨테이너 %s" % container_id)

    # --- 4. 상태 폴링 --------------------------------------------------------
    wait_finished(container_id)
    return container_id


def record(folder, media_id, comment_state):
    with open(PUBLISHED, "a", encoding="utf-8") as f:
        f.write("%s  media_id=%s  comment=%s  %s\n" % (
            folder, media_id, comment_state, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))


def find_on_instagram(caption):
    """최근 게시물 중 캡션이 같은 것의 media_id. 조회 실패 시 None (발행을 막지는 않음)."""
    try:
        r = _request("GET", "%s/media" % IG_USER_ID, {"fields": "id,caption,timestamp", "limit": "30"})
    except BaseException:
        print("경고: 최근 게시물 조회 실패 — 중복 확인을 건너뜁니다.")
        return None
    want = (caption or "").strip()
    for m in r.get("data", []):
        if (m.get("caption") or "").strip() == want:
            return m["id"]
    return None


def main():
    if not IG_USER_ID:
        die("IG_USER_ID 가 비어 있습니다.")
    if not TOKEN:
        die("IG_ACCESS_TOKEN 이 비어 있습니다.")
    if not RAW_BASE:
        die("RAW_BASE 가 비어 있습니다.")

    schedule_gate()
    folder = pick_folder()
    post_path = os.path.join(ROOT, "posts", folder, "post.json")
    if not os.path.exists(post_path):
        die("post.json 을 찾을 수 없습니다: %s" % post_path)

    post = json.load(open(post_path, encoding="utf-8"))
    if post.get("video"):
        print("발행 대상: %s (릴스)" % folder)
        container_id = reel_container(folder, post)
        kind = "시험용 릴스(비팔로워 전용, %s)" % str(post["trial"]).upper() if post.get("trial") else "릴스"
    else:
        container_id = image_container(folder, post)
        if container_id is None:
            return
        kind = "이미지 %d장" % len(post["slides"])

    # --- 5. 발행 ------------------------------------------------------------
    # 같은 캡션이 이미 계정에 있으면 발행하지 않는다 (기록 누락으로 인한 중복 발행 방지)
    dup = find_on_instagram(post["caption"])
    if dup:
        record(folder, dup, "skip-duplicate")
        print("같은 캡션의 게시물이 이미 있습니다 (media_id=%s). 발행하지 않고 기록만 남깁니다." % dup)
        return
    try:
        pub = _request("POST", "%s/media_publish" % IG_USER_ID, {"creation_id": container_id})
        media_id = pub["id"]
    except BaseException as e:
        # 오류 응답이어도 실제로는 올라갔을 수 있다 — 확인 후 기록. 어느 쪽이든 자동 재시도는 막는다.
        time.sleep(20)
        media_id = find_on_instagram(post["caption"])
        record(folder, media_id or "unknown", "publish-error-check-app")
        print("media_publish 오류: %r — 계정 확인 결과 %s. 자동 재시도하지 않도록 기록했습니다." % (
            e, "발행됨 (media_id=%s)" % media_id if media_id else "발행 안 됨(앱에서 확인 필요)"))
        sys.exit(1)
    print("발행 완료. media_id=%s" % media_id)
    record(folder, media_id, "pending")

    # --- 6. 첫 댓글 ---------------------------------------------------------
    comment = (post.get("first_comment") or "").strip()
    comment_ok = False
    if comment:
        try:
            c = _request("POST", "%s/comments" % media_id, {"message": comment})
            print("첫 댓글 완료. comment_id=%s" % c.get("id"))
            comment_ok = True
        except BaseException:
            print("경고: 첫 댓글 실패. 게시물은 정상 발행되었습니다. 앱에서 직접 달아주세요.")

    # --- 6-1. 추가 댓글 (post.json "extra_comments": ["...", ...], 2026-11-17) ----
    # 실패해도 발행·기록에는 영향이 없도록 전부 감싼다.
    try:
        extras = post.get("extra_comments") or []
        if isinstance(extras, str):
            extras = [extras]
        for n, extra in enumerate(extras):
            extra = (extra or "").strip()
            if not extra:
                continue
            time.sleep(5)
            try:
                c2 = _request("POST", "%s/comments" % media_id, {"message": extra})
                print("추가 댓글 %d 완료. comment_id=%s" % (n + 1, c2.get("id")))
            except BaseException:
                print("경고: 추가 댓글 %d 실패. 앱에서 직접 달아주세요." % (n + 1))
    except BaseException:
        print("경고: 추가 댓글 처리 중 오류. 앱에서 직접 달아주세요.")

    # --- 7. 기록 (발행 직후 남긴 줄의 comment 상태를 확정) ------------------------
    lines = open(PUBLISHED, encoding="utf-8").read().split("\n")
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith(folder + "  ") and "comment=pending" in lines[i]:
            lines[i] = lines[i].replace("comment=pending", "comment=" + ("ok" if comment_ok else "manual"))
            break
    open(PUBLISHED, "w", encoding="utf-8").write("\n".join(lines))

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### 발행 완료: %s\n\n" % folder)
            f.write("- media_id: `%s`\n" % media_id)
            f.write("- 형식: %s\n" % kind)
            f.write("- 첫 댓글: %s\n" % ("자동 등록됨" if comment_ok else "실패 — 수동 등록 필요"))
            f.write("\n**대체텍스트가 실제로 반영됐는지 인스타그램 앱에서 한 번 확인하세요.** "
                    "(게시물 … → 수정 → 각 사진의 대체 텍스트)\n")


if __name__ == "__main__":
    main()
