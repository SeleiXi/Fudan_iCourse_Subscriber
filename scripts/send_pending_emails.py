#!/usr/bin/env python3
"""Send all processed-but-unsent lecture summaries."""

import argparse
import os
import re
import sys
from collections import OrderedDict

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src import config  # noqa: E402
from src.database import Database  # noqa: E402
from src.emailer import Emailer  # noqa: E402

_REMINDER_HEADING_RE = re.compile("^#{3,6}\\s*\u3010\u8bfe\u7a0b\u4e8b\u9879\u63d0\u9192\u3011\\s*$")
_MARKDOWN_HEADING_RE = re.compile(r"^#{3,6}\s+")
_GLOBAL_REMINDER_TITLE = "\u8bfe\u7a0b\u4e8b\u9879\u63d0\u9192\u603b\u89c8"
_GLOBAL_REMINDER_HEADING = "### \u3010\u8bfe\u7a0b\u4e8b\u9879\u63d0\u9192\u3011\u603b\u89c8"


def _extract_course_reminders(summary: str) -> str:
    lines = (summary or "").splitlines()
    in_section = False
    collected: list[str] = []

    for line in lines:
        stripped = line.strip()
        if _REMINDER_HEADING_RE.match(stripped):
            in_section = True
            continue
        if in_section and _MARKDOWN_HEADING_RE.match(stripped):
            break
        if in_section:
            collected.append(line.rstrip())

    return "\n".join(collected).strip()


def _build_global_reminder_summary(items: list[dict]) -> str:
    by_course: OrderedDict[str, list[dict]] = OrderedDict()
    for item in items:
        by_course.setdefault(item["course_title"], []).append(item)

    sections: list[str] = []
    for course_title, lectures in by_course.items():
        course_sections: list[str] = []
        seen: set[str] = set()

        for lecture in lectures:
            reminder = _extract_course_reminders(lecture.get("summary", ""))
            if not reminder or reminder in seen:
                continue
            seen.add(reminder)

            lecture_label = lecture.get("sub_title") or lecture.get("sub_id") or "Untitled"
            lecture_date = lecture.get("date", "")
            if lecture_date:
                lecture_label = f"{lecture_label} ({lecture_date})"

            course_sections.append(f"##### {lecture_label}")
            course_sections.append(reminder)

        if not course_sections:
            continue

        sections.append(f"#### {course_title}")
        sections.extend(course_sections)

    if not sections:
        return ""

    return "\n\n".join([_GLOBAL_REMINDER_HEADING, *sections])


def main() -> int:
    parser = argparse.ArgumentParser(description="Send pending lecture summary emails.")
    parser.add_argument("--db", default="data/icourse.db", help="Database path (default: data/icourse.db)")
    args = parser.parse_args()

    if not os.path.isfile(args.db):
        print("[Email] No database file, skipping.")
        return 0

    if not config.SMTP_EMAIL or not config.SMTP_PASSWORD or not config.RECEIVER_EMAIL:
        print("[Email] SMTP configuration incomplete, skipping.")
        return 0

    db = Database(args.db)
    items = db.get_unsent_lectures()
    if not items:
        print("[Email] No pending lecture summaries, skipping.")
        return 0

    print(f"[Email] Sending {len(items)} pending lecture(s)...")
    by_course: OrderedDict[str, list[dict]] = OrderedDict()
    for item in items:
        by_course.setdefault(item["course_title"], []).append(item)

    emailer = Emailer()
    sent_count = 0
    all_ok = True

    for course_title, course_items in by_course.items():
        reminder_summary = _build_global_reminder_summary(course_items)
        payload = list(course_items)
        if reminder_summary:
            payload = [
                {
                    "sub_id": "__global_reminder__",
                    "course_title": course_title,
                    "sub_title": _GLOBAL_REMINDER_TITLE,
                    "date": "",
                    "summary": reminder_summary,
                },
                *payload,
            ]

        if emailer.send(payload):
            course_sub_ids = [str(item["sub_id"]) for item in course_items]
            db.mark_emailed_batch(course_sub_ids)
            sent_count += len(course_sub_ids)
            print(f"[Email] Marked {len(course_sub_ids)} lecture(s) as emailed for {course_title}.")
        else:
            all_ok = False
            print(f"[Email] Course email failed for {course_title}; lectures remain pending for retry.")

    if sent_count == 0:
        print("[Email] Send failed; lectures remain pending for retry.")
        return 1

    print(f"[Email] Marked {sent_count} lecture(s) as emailed in total.")
    if not all_ok:
        print("[Email] Some course emails failed; unsent lectures remain pending for retry.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
