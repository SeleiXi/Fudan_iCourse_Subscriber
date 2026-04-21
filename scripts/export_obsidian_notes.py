#!/usr/bin/env python3
"""Export iCourse summaries as plain Markdown files for Obsidian."""

from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
from pathlib import Path


_INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(value: str, fallback: str = "Untitled") -> str:
    value = (value or fallback).strip()
    value = _INVALID_PATH_CHARS.sub("_", value)
    value = re.sub(r"\s+", " ", value).strip(" .")
    return value[:120] or fallback


def frontmatter(fields: dict[str, object]) -> str:
    lines = ["---"]
    for key, value in fields.items():
        if value is None:
            value = ""
        text = str(value).replace('"', '\\"')
        lines.append(f'{key}: "{text}"')
    lines.append("---")
    return "\n".join(lines)


def lecture_status(row: sqlite3.Row) -> str:
    if row["error_stage"] or row["error_msg"]:
        return "error"
    if row["emailed_at"]:
        return "emailed"
    if row["processed_at"]:
        return "processed"
    return "pending"


def write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content.rstrip() + "\n", encoding="utf-8")


def export_notes(db_path: Path, out_dir: Path) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True)

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    courses = conn.execute(
        "SELECT course_id, title, COALESCE(teacher, '') AS teacher FROM courses ORDER BY title, course_id"
    ).fetchall()

    index_lines = [
        "# iCourse Notes",
        "",
        "Generated from Fudan iCourse Subscriber.",
        "",
    ]
    exported = 0

    for course in courses:
        lectures = conn.execute(
            """
            SELECT
              sub_id,
              COALESCE(sub_title, '') AS sub_title,
              COALESCE(date, '') AS date,
              COALESCE(summary, '') AS summary,
              COALESCE(transcript, '') AS transcript,
              COALESCE(processed_at, '') AS processed_at,
              COALESCE(emailed_at, '') AS emailed_at,
              COALESCE(error_stage, '') AS error_stage,
              COALESCE(error_msg, '') AS error_msg,
              COALESCE(summary_model, '') AS summary_model
            FROM lectures
            WHERE course_id = ?
            ORDER BY date, CAST(sub_id AS INTEGER), sub_id
            """,
            (course["course_id"],),
        ).fetchall()
        if not lectures:
            continue

        course_dir = out_dir / "Courses" / safe_name(course["title"], course["course_id"])
        course_index = [
            frontmatter(
                {
                    "course_id": course["course_id"],
                    "course": course["title"],
                    "teacher": course["teacher"],
                    "type": "course_index",
                }
            ),
            "",
            f"# {course['title']}",
            "",
            f"- Course ID: `{course['course_id']}`",
            f"- Teacher: {course['teacher'] or '(unknown)'}",
            f"- Lectures: {len(lectures)}",
            "",
            "## Lectures",
            "",
        ]
        total_summary = [
            frontmatter(
                {
                    "course_id": course["course_id"],
                    "course": course["title"],
                    "teacher": course["teacher"],
                    "type": "course_total_summary",
                }
            ),
            "",
            f"# {course['title']} total summary",
            "",
        ]

        index_lines.append(f"- [[Courses/{safe_name(course['title'], course['course_id'])}/README|{course['title']}]]")

        for lecture in lectures:
            title = lecture["sub_title"] or lecture["sub_id"]
            filename = f"{safe_name(lecture['date'] + ' ' + title, lecture['sub_id'])}.md"
            rel = f"Lectures/{filename[:-3]}"
            course_index.append(f"- [[{rel}|{title}]] ({lecture['date'] or 'unknown date'})")

            summary = lecture["summary"].strip() or "_No summary yet._"
            total_summary.extend(
                [
                    f"## {title}",
                    "",
                    f"Date: {lecture['date'] or '(unknown)'}",
                    "",
                    summary,
                    "",
                ]
            )

            body = [
                frontmatter(
                    {
                        "course_id": course["course_id"],
                        "course": course["title"],
                        "teacher": course["teacher"],
                        "sub_id": lecture["sub_id"],
                        "lecture": title,
                        "date": lecture["date"],
                        "status": lecture_status(lecture),
                        "summary_model": lecture["summary_model"],
                        "processed_at": lecture["processed_at"],
                        "emailed_at": lecture["emailed_at"],
                    }
                ),
                "",
                f"# {title}",
                "",
                f"- Course: [[../README|{course['title']}]]",
                f"- Date: {lecture['date'] or '(unknown)'}",
                f"- Sub ID: `{lecture['sub_id']}`",
                f"- Status: {lecture_status(lecture)}",
                "",
                "## Summary",
                "",
                summary,
            ]
            if lecture["error_stage"] or lecture["error_msg"]:
                body.extend(
                    [
                        "",
                        "## Processing Error",
                        "",
                        f"- Stage: {lecture['error_stage']}",
                        f"- Message: {lecture['error_msg']}",
                    ]
                )

            write_text(course_dir / "Lectures" / filename, "\n".join(body))
            exported += 1

        write_text(course_dir / "README.md", "\n".join(course_index))
        write_text(course_dir / "total_summary.md", "\n".join(total_summary))

    index_lines.extend(["", f"Exported lectures: {exported}", ""])
    write_text(out_dir / "README.md", "\n".join(index_lines))
    write_text(
        out_dir / "AGENTS.md",
        "# Obsidian export branch\n\nThis branch is generated by GitHub Actions. Do not edit generated `Courses/` files directly.\n",
    )
    conn.close()
    print(f"Exported {exported} lecture note(s) to {out_dir}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/icourse.db")
    parser.add_argument("--out", default="obsidian-export")
    args = parser.parse_args()

    db_path = Path(args.db)
    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")

    export_notes(db_path, Path(args.out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
