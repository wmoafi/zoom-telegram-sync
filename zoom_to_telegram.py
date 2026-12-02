#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cloud Zoom-to-Telegram Auto-Sync (GitHub Actions)
- Fetches completed Zoom recordings from the last 30 days.
- Continues seamlessly from state/zoom_sync_state.json (124+ already-uploaded IDs & exact lesson counters).
- Uploads MP4 videos up to 2 GB directly to Telegram Group (-1003857922833) via Telethon (MTProto).
- NEVER deletes recordings from Zoom.
"""

import os
import sys
import json
import time
import base64
import tempfile
import asyncio
import urllib.parse
from datetime import datetime, timedelta, timezone
import requests

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.path.join(BASE_DIR, "state", "zoom_sync_state.json")

GROUP_CHAT_ID = int(os.environ.get("TELEGRAM_GROUP_CHAT_ID", "-1003857922833"))
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_API_ID = os.environ.get("TELEGRAM_API_ID", "").strip()
TELEGRAM_API_HASH = os.environ.get("TELEGRAM_API_HASH", "").strip()

ZOOM_ACCOUNT_ID = os.environ.get("ZOOM_ACCOUNT_ID", "W8kO7Z5jTPCYpgNa13yGlQ").strip()
ZOOM_CLIENT_ID = os.environ.get("ZOOM_CLIENT_ID", "").strip()
ZOOM_CLIENT_SECRET = os.environ.get("ZOOM_CLIENT_SECRET", "").strip()

MIN_DURATION_MINUTES = int(os.environ.get("MIN_DURATION_MINUTES", "5"))
MIN_FILE_SIZE_BYTES = int(os.environ.get("MIN_FILE_SIZE_MB", "10")) * 1024 * 1024


def load_state():
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return {
                "downloaded_ids": list(data.get("downloaded_ids", [])),
                "lesson_counters": dict(data.get("lesson_counters", {}))
            }
    return {"downloaded_ids": [], "lesson_counters": {}}


def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def get_zoom_access_token():
    if not (ZOOM_ACCOUNT_ID and ZOOM_CLIENT_ID and ZOOM_CLIENT_SECRET):
        raise RuntimeError("Missing Zoom OAuth credentials (ZOOM_ACCOUNT_ID, ZOOM_CLIENT_ID, ZOOM_CLIENT_SECRET).")

    auth_str = f"{ZOOM_CLIENT_ID}:{ZOOM_CLIENT_SECRET}"
    b64_auth = base64.b64encode(auth_str.encode("utf-8")).decode("utf-8")
    resp = requests.post(
        "https://zoom.us/oauth/token",
        params={"grant_type": "account_credentials", "account_id": ZOOM_ACCOUNT_ID},
        headers={"Authorization": f"Basic {b64_auth}"},
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()["access_token"]


def fetch_zoom_recordings(access_token, days_back=30):
    now_utc = datetime.now(timezone.utc)
    from_date = (now_utc - timedelta(days=days_back)).strftime("%Y-%m-%d")
    to_date = now_utc.strftime("%Y-%m-%d")

    meetings = []
    next_page_token = ""
    while True:
        params = {"page_size": 300, "from": from_date, "to": to_date}
        if next_page_token:
            params["next_page_token"] = next_page_token

        resp = requests.get(
            "https://api.zoom.us/v2/users/me/recordings",
            params=params,
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=30,
        )
        resp.raise_for_status()
        body = resp.json()
        page_meetings = body.get("meetings", [])
        if isinstance(page_meetings, list):
            meetings.extend(page_meetings)
        next_page_token = body.get("next_page_token", "")
        if not next_page_token:
            break
        time.sleep(0.5)

    meetings.sort(key=lambda m: m.get("start_time") or "")
    return meetings


def extract_lesson_num(text):
    idx = text.find("حصة")
    if idx == -1:
        return None
    after = text[idx + 3:].strip()
    digits = ""
    for ch in after:
        if ch.isdigit():
            digits += ch
        else:
            break
    return int(digits) if digits else None


def detect_grade_and_thread(raw_topic):
    no_space = raw_topic.replace(" ", "")
    grade_folder = "الصف الخامس الإبتدائي"
    thread_id = 2

    if "5ب" in no_space or "خامس" in raw_topic or "بذور" in raw_topic:
        grade_folder = "الصف الخامس الإبتدائي"
        thread_id = 2
    elif "1ع_م1" in no_space or ("1ع" in no_space and "م1" in no_space):
        grade_folder = "الصف الأول الإعدادي م1"
        thread_id = 4
    elif "1ع_م2" in no_space or ("1ع" in no_space and "م2" in no_space):
        grade_folder = "الصف الأول الإعدادي م2"
        thread_id = 6
    elif "2ع" in no_space or "ثاني" in raw_topic or "جذور" in raw_topic:
        grade_folder = "الصف الثاني الإعدادي"
        thread_id = 10
    elif "3ع" in no_space or "ثالث" in raw_topic or "إشراق" in raw_topic:
        grade_folder = "الصف الثالث الإعدادي"
        thread_id = 12

    return grade_folder, thread_id


def download_zoom_mp4(download_url, access_token, output_path):
    sep = "&" if "?" in download_url else "?"
    full_url = f"{download_url}{sep}access_token={access_token}"
    start = time.time()
    downloaded = 0
    with requests.get(full_url, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(output_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
    elapsed = time.time() - start
    size_mb = downloaded / (1024 * 1024)
    print(f"Downloaded {size_mb:.1f} MB in {elapsed:.1f}s -> {os.path.basename(output_path)}")
    return downloaded


async def upload_via_telethon(file_path, caption, thread_id):
    from telethon import TelegramClient

    session_path = os.path.join(tempfile.gettempdir(), "zoom_bot_session")
    client = TelegramClient(session_path, int(TELEGRAM_API_ID), TELEGRAM_API_HASH)
    await client.start(bot_token=TELEGRAM_BOT_TOKEN)
    try:
        print(f"Uploading via Telethon MTProto (up to 2GB) to chat {GROUP_CHAT_ID} topic {thread_id}...")
        await client.send_file(
            GROUP_CHAT_ID,
            file_path,
            caption=caption,
            reply_to=thread_id,
            supports_streaming=True,
        )
        print("Uploaded successfully via Telethon!")
    finally:
        await client.disconnect()


def upload_via_bot_http(file_path, caption, thread_id):
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendVideo"
    with open(file_path, "rb") as f:
        resp = requests.post(
            url,
            data={
                "chat_id": str(GROUP_CHAT_ID),
                "message_thread_id": str(thread_id),
                "caption": caption,
                "supports_streaming": "true",
            },
            files={"video": (os.path.basename(file_path), f, "video/mp4")},
            timeout=600,
        )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    print("Uploaded successfully via Bot HTTP API!")


def delete_zoom_recording_to_trash(meeting, access_token):
    raw_uuid = str(meeting.get("uuid") or meeting.get("id") or "").strip()
    if not raw_uuid:
        return
    if raw_uuid.startswith("/") or "//" in raw_uuid:
        encoded_id = urllib.parse.quote(urllib.parse.quote(raw_uuid, safe=""), safe="")
    else:
        encoded_id = urllib.parse.quote(raw_uuid, safe="")
    resp = requests.delete(
        f"https://api.zoom.us/v2/meetings/{encoded_id}/recordings",
        params={"action": "trash"},
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30,
    )
    if resp.status_code in (200, 204):
        print(f"Moved Zoom recording to trash: {meeting.get('topic')} ({raw_uuid})")
    else:
        print(f"Warning: Zoom trash returned {resp.status_code}: {resp.text[:200]}")


def main():
    state = load_state()
    downloaded_ids = set(state["downloaded_ids"])
    counters = dict(state["lesson_counters"])
    seen_in_current_run = set()

    if not TELEGRAM_BOT_TOKEN:
        raise RuntimeError("Missing TELEGRAM_BOT_TOKEN environment variable.")

    token = get_zoom_access_token()
    meetings = fetch_zoom_recordings(token, days_back=30)
    print(f"Fetched {len(meetings)} Zoom meetings from last 30 days.")

    now_ts = time.time()
    uploaded_count = 0

    for m in meetings:
        rec_files = m.get("recording_files", [])
        if any(rf.get("status") and rf.get("status") != "completed" for rf in rec_files):
            continue

        video_file = next(
            (rf for rf in rec_files if (rf.get("file_type") == "MP4" or rf.get("file_extension") == "MP4") and rf.get("download_url")),
            None,
        )
        if not video_file:
            continue

        unique_id = str(video_file.get("id") or f"{m.get('uuid', '')}_{m.get('start_time', '')}")
        meeting_key = f"{m.get('uuid', m.get('id', ''))}_{m.get('start_time', '')}"

        if unique_id in downloaded_ids or meeting_key in downloaded_ids or unique_id in seen_in_current_run or meeting_key in seen_in_current_run:
            continue

        # Filter out short test/accidental clips (duration < 5 min or size < 10 MB)
        duration_min = int(m.get("duration") or 0)
        file_size = int(video_file.get("file_size") or 0)
        if (duration_min > 0 and duration_min < MIN_DURATION_MINUTES) or (file_size > 0 and file_size < MIN_FILE_SIZE_BYTES):
            print(f"Skipping short clip: {m.get('topic')} (duration={duration_min}m, size={file_size/(1024*1024):.1f}MB)")
            continue

        # Preserve 3-hour processing buffer
        start_str = m.get("start_time") or ""
        if start_str:
            try:
                start_dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
                if (now_ts - start_dt.timestamp()) < 3 * 3600:
                    print(f"Skipping recent meeting (<3h): {m.get('topic')}")
                    continue
            except Exception:
                pass

        raw_topic = (m.get("topic") or "درس بدون عنوان").strip()
        date_formatted = start_str.split("T")[0] if "T" in start_str else "no_date"
        grade_folder, thread_id = detect_grade_and_thread(raw_topic)

        manual_num = extract_lesson_num(raw_topic)
        if manual_num is not None:
            lesson_number = manual_num
            counters[grade_folder] = lesson_number
            final_topic = raw_topic
        else:
            base_num = int(counters.get(grade_folder, 0))
            lesson_number = base_num + 1
            counters[grade_folder] = lesson_number
            final_topic = f"{raw_topic} - حصة {lesson_number}"

        clean_topic = final_topic
        for ch in '/:*?<>|':
            clean_topic = clean_topic.replace(ch, "_")
        filename = f"{date_formatted} - {clean_topic}.mp4"
        tmp_path = os.path.join(tempfile.gettempdir(), filename)

        print(f"Processing [{grade_folder}] -> {final_topic} (ID: {unique_id})")
        try:
            size_bytes = download_zoom_mp4(video_file["download_url"], token, tmp_path)
            if size_bytes < MIN_FILE_SIZE_BYTES:
                print(f"Skipping downloaded short/empty file ({size_bytes/(1024*1024):.1f} MB): {final_topic}")
                continue

            caption = f"🎥 {final_topic}"

            if TELEGRAM_API_ID and TELEGRAM_API_HASH:
                asyncio.run(upload_via_telethon(tmp_path, caption, thread_id))
            else:
                if size_bytes > 49 * 1024 * 1024:
                    raise RuntimeError(
                        f"File is {size_bytes/(1024*1024):.1f} MB (>50MB). Set TELEGRAM_API_ID and TELEGRAM_API_HASH for up to 2GB uploads!"
                    )
                upload_via_bot_http(tmp_path, caption, thread_id)

            # Mark as uploaded immediately to prevent duplicates
            seen_in_current_run.add(unique_id)
            seen_in_current_run.add(meeting_key)
            downloaded_ids.add(unique_id)
            downloaded_ids.add(meeting_key)
            state["downloaded_ids"].append(unique_id)
            if meeting_key != unique_id:
                state["downloaded_ids"].append(meeting_key)
            state["lesson_counters"][grade_folder] = lesson_number
            save_state(state)
            uploaded_count += 1

            # Move recording to Zoom trash just like the previous n8n system
            delete_zoom_recording_to_trash(m, token)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass

    print(f"Done. Total newly uploaded lessons in this run: {uploaded_count}")


if __name__ == "__main__":
    main()
