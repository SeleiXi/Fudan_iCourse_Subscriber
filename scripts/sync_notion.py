#!/usr/bin/env python3
"""Sync iCourse SQLite data into Notion pages and database."""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from typing import Any

import requests

NOTION_VERSION = "2022-06-28"
ROOT_PAGE_TITLE = os.getenv("NOTION_ROOT_PAGE_TITLE", "iCourse Lectures")
DATABASE_TITLE = os.getenv("NOTION_DATABASE_TITLE", "26Spring数据库")
COURSE_INDEX_TITLE = os.getenv("NOTION_COURSE_INDEX_TITLE", "Courses")
_NOTION_INVALID_TEXT_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")
_NOTION_APPEND_BATCH_SIZE = 25
_NOTION_APPEND_MAX_BYTES = 350_000


def sanitize_notion_text(text: str) -> str:
    text = text or ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _NOTION_INVALID_TEXT_RE.sub("", text)


def text_chunks(text: str, limit: int = 1800) -> list[str]:
    text = sanitize_notion_text(text)
    if not text:
        return [""]
    out: list[str] = []
    for para in text.split("\n"):
        if not para:
            out.append("")
            continue
        while len(para) > limit:
            cut = para.rfind(" ", 0, limit)
            if cut < limit // 2:
                cut = limit
            out.append(para[:cut])
            para = para[cut:].lstrip()
        out.append(para)
    return out


def rich_text(text: str) -> list[dict[str, Any]]:
    items = []
    for chunk in text_chunks(text, 1800):
        if not chunk:
            continue
        items.append({"type": "text", "text": {"content": chunk}})
    return items or [{"type": "text", "text": {"content": ""}}]


def paragraph_block(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": rich_text(text)}}


def heading_block(level: int, text: str) -> dict[str, Any]:
    key = {1: "heading_1", 2: "heading_2", 3: "heading_3"}[level]
    return {"object": "block", "type": key, key: {"rich_text": rich_text(text)}}


def bulleted_block(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rich_text(text)}}


def numbered_block(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "numbered_list_item", "numbered_list_item": {"rich_text": rich_text(text)}}


def code_block(text: str) -> dict[str, Any]:
    return {
        "object": "block",
        "type": "code",
        "code": {"rich_text": rich_text(text), "language": "plain text"},
    }


def markdown_to_blocks(text: str) -> list[dict[str, Any]]:
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return [paragraph_block("(empty)")]

    blocks: list[dict[str, Any]] = []
    in_code = False
    code_lines: list[str] = []

    for raw in text.split("\n"):
        line = raw.rstrip()
        stripped = line.strip()

        if stripped.startswith("```"):
            if in_code:
                blocks.append(code_block("\n".join(code_lines)))
                code_lines = []
                in_code = False
            else:
                in_code = True
            continue

        if in_code:
            code_lines.append(line)
            continue

        if not stripped:
            continue
        if stripped.startswith("### "):
            blocks.append(heading_block(3, stripped[4:].strip()))
        elif stripped.startswith("## "):
            blocks.append(heading_block(2, stripped[3:].strip()))
        elif stripped.startswith("# "):
            blocks.append(heading_block(1, stripped[2:].strip()))
        elif re.match(r"^[-*]\s+", stripped):
            blocks.append(bulleted_block(re.sub(r"^[-*]\s+", "", stripped)))
        elif re.match(r"^\d+\.\s+", stripped):
            blocks.append(numbered_block(re.sub(r"^\d+\.\s+", "", stripped)))
        else:
            blocks.append(paragraph_block(stripped))

    if in_code and code_lines:
        blocks.append(code_block("\n".join(code_lines)))

    return blocks or [paragraph_block("(empty)")]


def transcript_to_blocks(text: str) -> list[dict[str, Any]]:
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return [paragraph_block("(empty)")]
    blocks: list[dict[str, Any]] = []
    for chunk in text_chunks(text, 1500):
        if chunk == "":
            continue
        blocks.append(paragraph_block(chunk))
    return blocks or [paragraph_block("(empty)")]


class NotionClient:
    def __init__(self, token: str):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Notion-Version": NOTION_VERSION,
                "Content-Type": "application/json",
            }
        )

    def request(self, method: str, path: str, *, json_body: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"https://api.notion.com/v1{path}"
        for attempt in range(6):
            resp = self.session.request(method, url, json=json_body, timeout=60)
            if resp.status_code == 429:
                retry = float(resp.headers.get("Retry-After", "1"))
                time.sleep(retry + 0.5)
                continue
            if resp.status_code >= 500 and attempt < 5:
                time.sleep(1.5 * (attempt + 1))
                continue
            try:
                resp.raise_for_status()
            except requests.HTTPError as exc:
                detail = resp.text
                try:
                    payload = resp.json()
                except ValueError:
                    payload = None
                if isinstance(payload, dict):
                    message = payload.get("message")
                    code = payload.get("code")
                    request_id = payload.get("request_id")
                    detail_parts = [part for part in (code, message) if part]
                    if request_id:
                        detail_parts.append(f"request_id={request_id}")
                    if detail_parts:
                        detail = " | ".join(detail_parts)
                raise requests.HTTPError(
                    f"{method} {path} failed with HTTP {resp.status_code}: {detail}",
                    response=resp,
                ) from exc
            if not resp.text:
                return {}
            return resp.json()
        raise RuntimeError(f"Notion request failed after retries: {method} {path}")

    @staticmethod
    def _children_batches(children: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        batches: list[list[dict[str, Any]]] = []
        batch: list[dict[str, Any]] = []
        batch_bytes = 0

        for child in children:
            child_bytes = len(
                json.dumps({"children": [child]}, ensure_ascii=False).encode("utf-8")
            )
            if batch and (
                len(batch) >= _NOTION_APPEND_BATCH_SIZE
                or batch_bytes + child_bytes > _NOTION_APPEND_MAX_BYTES
            ):
                batches.append(batch)
                batch = []
                batch_bytes = 0

            batch.append(child)
            batch_bytes += child_bytes

        if batch:
            batches.append(batch)

        return batches

    def create_page(self, parent_page_id: str, title: str, children: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {
            "parent": {"type": "page_id", "page_id": parent_page_id},
            "properties": {"title": {"title": [{"type": "text", "text": {"content": title}}]}},
        }
        if children:
            body["children"] = children
        return self.request("POST", "/pages", json_body=body)

    def update_page_properties(self, page_id: str, properties: dict[str, Any], archived: bool | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"properties": properties}
        if archived is not None:
            body["archived"] = archived
        return self.request("PATCH", f"/pages/{page_id}", json_body=body)

    def create_database(self, parent_page_id: str, title: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self.request(
            "POST",
            "/databases",
            json_body={
                "parent": {"type": "page_id", "page_id": parent_page_id},
                "title": [{"type": "text", "text": {"content": title}}],
                "properties": properties,
            },
        )

    def create_database_page(self, database_id: str, properties: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/pages", json_body={"parent": {"database_id": database_id}, "properties": properties})

    def block_children(self, block_id: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor = None
        while True:
            suffix = f"/blocks/{block_id}/children?page_size=100"
            if cursor:
                suffix += f"&start_cursor={cursor}"
            data = self.request("GET", suffix)
            items.extend(data.get("results", []))
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
        return items

    def append_children(self, block_id: str, children: list[dict[str, Any]]) -> None:
        for batch in self._children_batches(children):
            self.request("PATCH", f"/blocks/{block_id}/children", json_body={"children": batch})

    def archive_block(self, block_id: str) -> None:
        self.request("PATCH", f"/blocks/{block_id}", json_body={"archived": True})

    def archive_page(self, page_id: str) -> None:
        self.request("PATCH", f"/pages/{page_id}", json_body={"archived": True})


@dataclass
class Lecture:
    course_id: str
    course_title: str
    teacher: str
    sub_id: str
    sub_title: str
    date: str
    transcript: str
    summary: str
    processed_at: str
    emailed_at: str
    error_stage: str
    error_msg: str
    summary_model: str


class SyncState:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.execute(
            "CREATE TABLE IF NOT EXISTS notion_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notion_map (
                entity_type TEXT NOT NULL,
                local_id TEXT NOT NULL,
                notion_id TEXT NOT NULL,
                PRIMARY KEY (entity_type, local_id)
            )
            """
        )
        self.conn.commit()

    def get_map(self, entity_type: str, local_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT notion_id FROM notion_map WHERE entity_type = ? AND local_id = ?",
            (entity_type, local_id),
        ).fetchone()
        return row[0] if row else None

    def set_map(self, entity_type: str, local_id: str, notion_id: str) -> None:
        self.conn.execute(
            "INSERT INTO notion_map(entity_type, local_id, notion_id) VALUES (?, ?, ?) ON CONFLICT(entity_type, local_id) DO UPDATE SET notion_id = excluded.notion_id",
            (entity_type, local_id, notion_id),
        )
        self.conn.commit()

    def delete_map(self, entity_type: str, local_id: str) -> None:
        self.conn.execute(
            "DELETE FROM notion_map WHERE entity_type = ? AND local_id = ?",
            (entity_type, local_id),
        )
        self.conn.commit()

    def items_for_entity(self, entity_type: str) -> list[tuple[str, str]]:
        return self.conn.execute(
            "SELECT local_id, notion_id FROM notion_map WHERE entity_type = ? ORDER BY local_id",
            (entity_type,),
        ).fetchall()


def select_lectures(conn: sqlite3.Connection) -> list[Lecture]:
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        """
        SELECT
          c.course_id,
          c.title AS course_title,
          COALESCE(c.teacher, '') AS teacher,
          l.sub_id,
          COALESCE(l.sub_title, '') AS sub_title,
          COALESCE(l.date, '') AS date,
          COALESCE(l.transcript, '') AS transcript,
          COALESCE(l.summary, '') AS summary,
          COALESCE(l.processed_at, '') AS processed_at,
          COALESCE(l.emailed_at, '') AS emailed_at,
          COALESCE(l.error_stage, '') AS error_stage,
          COALESCE(l.error_msg, '') AS error_msg,
          COALESCE(l.summary_model, '') AS summary_model
        FROM lectures l
        JOIN courses c ON c.course_id = l.course_id
        ORDER BY c.title, l.date, l.sub_title, l.sub_id
        """
    ).fetchall()
    return [Lecture(**dict(row)) for row in rows]


def ensure_child_page(client: NotionClient, state: SyncState, entity_type: str, local_id: str, parent_page_id: str, title: str, initial_blocks: list[dict[str, Any]] | None = None) -> tuple[str, str]:
    notion_id = state.get_map(entity_type, local_id)
    if notion_id:
        page = client.update_page_properties(
            notion_id,
            {"title": {"title": [{"type": "text", "text": {"content": title[:200]}}]}},
        )
    else:
        page = client.create_page(parent_page_id, title[:200], initial_blocks)
        notion_id = page["id"]
        state.set_map(entity_type, local_id, notion_id)
    return notion_id, page["url"]


def replace_page_content(client: NotionClient, page_id: str, blocks: list[dict[str, Any]]) -> None:
    for child in client.block_children(page_id):
        if child.get("type") in {"child_page", "child_database"}:
            continue
        client.archive_block(child["id"])
    if blocks:
        client.append_children(page_id, blocks)


def database_properties() -> dict[str, Any]:
    return {
        "Name": {"title": {}},
        "Transcript Page": {"url": {}},
        "Summary Page": {"url": {}},
        "Lecture Page": {"url": {}},
        "Course Page": {"url": {}},
        "Course": {"rich_text": {}},
        "Lecture": {"rich_text": {}},
        "Date": {"rich_text": {}},
        "Course ID": {"rich_text": {}},
        "Sub ID": {"rich_text": {}},
        "Teacher": {"rich_text": {}},
        "Status": {
            "select": {
                "options": [
                    {"name": "pending", "color": "yellow"},
                    {"name": "processed", "color": "blue"},
                    {"name": "emailed", "color": "green"},
                    {"name": "error", "color": "red"},
                ]
            }
        },
        "Summary Model": {"rich_text": {}},
        "Processed At": {"rich_text": {}},
        "Emailed At": {"rich_text": {}},
        "Error Stage": {"rich_text": {}},
        "Error Msg": {"rich_text": {}},
        "Summary Chars": {"number": {}},
        "Transcript Chars": {"number": {}},
    }


def ensure_root_and_db(client: NotionClient, state: SyncState, parent_page_id: str, *, force_reset_database: bool = False) -> tuple[str, str, str]:
    root_id = state.get_map("root_page", "default")
    if root_id:
        client.update_page_properties(
            root_id,
            {"title": {"title": [{"type": "text", "text": {"content": ROOT_PAGE_TITLE}}]}},
        )
    else:
        root = client.create_page(parent_page_id, ROOT_PAGE_TITLE, [paragraph_block("iCourse 自动同步根页面。")])
        root_id = root["id"]
        state.set_map("root_page", "default", root_id)

    db_id = state.get_map("database", "default")
    if force_reset_database and db_id:
        try:
            client.archive_block(db_id)
        except Exception as exc:  # noqa: BLE001
            print(f"warning: failed to archive old notion database {db_id}: {exc}", file=sys.stderr)
        db_id = None

    if not db_id:
        db = client.create_database(root_id, DATABASE_TITLE, database_properties())
        db_id = db["id"]
        state.set_map("database", "default", db_id)

    courses_page_id = state.get_map("courses_page", "default")
    if not courses_page_id:
        page = client.create_page(root_id, COURSE_INDEX_TITLE, [paragraph_block("按课程聚合的页面索引。")])
        courses_page_id = page["id"]
        state.set_map("courses_page", "default", courses_page_id)

    return root_id, db_id, courses_page_id


def lecture_status(lec: Lecture) -> str:
    if lec.error_stage or lec.error_msg:
        return "error"
    if lec.emailed_at:
        return "emailed"
    if lec.processed_at:
        return "processed"
    return "pending"


def row_properties(lec: Lecture, urls: dict[str, str]) -> dict[str, Any]:
    title = f"{lec.course_title}｜{lec.sub_title or lec.sub_id}"
    return {
        "Name": {"title": [{"type": "text", "text": {"content": title[:200]}}]},
        "Transcript Page": {"url": urls["transcript_page"]},
        "Summary Page": {"url": urls["summary_page"]},
        "Lecture Page": {"url": urls["lecture_page"]},
        "Course Page": {"url": urls["course_page"]},
        "Course": {"rich_text": rich_text(lec.course_title[:2000])},
        "Lecture": {"rich_text": rich_text((lec.sub_title or "")[:2000])},
        "Date": {"rich_text": rich_text((lec.date or "")[:2000])},
        "Course ID": {"rich_text": rich_text(lec.course_id)},
        "Sub ID": {"rich_text": rich_text(lec.sub_id)},
        "Teacher": {"rich_text": rich_text((lec.teacher or "")[:2000])},
        "Status": {"select": {"name": lecture_status(lec)}},
        "Summary Model": {"rich_text": rich_text((lec.summary_model or "")[:2000])},
        "Processed At": {"rich_text": rich_text((lec.processed_at or "")[:2000])},
        "Emailed At": {"rich_text": rich_text((lec.emailed_at or "")[:2000])},
        "Error Stage": {"rich_text": rich_text((lec.error_stage or "")[:2000])},
        "Error Msg": {"rich_text": rich_text((lec.error_msg or "")[:2000])},
        "Summary Chars": {"number": len(lec.summary or "")},
        "Transcript Chars": {"number": len(lec.transcript or "")},
    }


def archive_stale_lectures(client: NotionClient, state: SyncState, current_sub_ids: set[str]) -> int:
    archived = 0
    for entity_type in ("db_row", "lecture_page", "summary_page", "transcript_page"):
        for local_id, notion_id in list(state.items_for_entity(entity_type)):
            if local_id in current_sub_ids:
                continue
            try:
                client.archive_page(notion_id)
            except Exception as exc:  # noqa: BLE001
                print(f"warning: failed to archive {entity_type}:{local_id}: {exc}", file=sys.stderr)
            state.delete_map(entity_type, local_id)
            archived += 1
    return archived


def sync(db_path: str, parent_page_id: str, notion_token: str) -> None:
    conn = sqlite3.connect(db_path)
    state = SyncState(conn)
    client = NotionClient(notion_token)
    force_reset_database = os.getenv("NOTION_RESET_DATABASE", "").lower() in {"1", "true", "yes", "on"}

    root_id, db_id, courses_page_id = ensure_root_and_db(
        client, state, parent_page_id, force_reset_database=force_reset_database
    )
    if force_reset_database:
        for local_id, _ in list(state.items_for_entity("db_row")):
            state.delete_map("db_row", local_id)
    lectures = select_lectures(conn)
    current_sub_ids = {lec.sub_id for lec in lectures}
    archived = archive_stale_lectures(client, state, current_sub_ids)

    created = updated = 0
    lectures_by_course: dict[str, list[Lecture]] = {}
    course_meta: dict[str, tuple[str, str]] = {}
    for lec in lectures:
        lectures_by_course.setdefault(lec.course_id, []).append(lec)
        course_meta[lec.course_id] = (lec.course_title or lec.course_id, lec.teacher or "")

    for course_id, (course_title, teacher) in course_meta.items():
        course_page_id, course_page_url = ensure_child_page(
            client,
            state,
            "course_page",
            course_id,
            courses_page_id,
            course_title,
            [
                heading_block(1, course_title),
                paragraph_block(f"Course ID: {course_id}"),
                paragraph_block(f"Teacher: {teacher or '(unknown)'}"),
                paragraph_block("该课程的具体 lecture / summary / transcript / total_summary 子页面由自动同步脚本维护。"),
            ],
        )
        total_summary_page_id, total_summary_page_url = ensure_child_page(
            client,
            state,
            "course_total_summary_page",
            course_id,
            course_page_id,
            "total_summary",
        )
        summary_blocks: list[dict[str, Any]] = [heading_block(1, f"{course_title} total_summary")]
        if lectures_by_course.get(course_id):
            for course_lecture in lectures_by_course[course_id]:
                lecture_title = course_lecture.sub_title or course_lecture.sub_id
                summary_blocks.append(heading_block(2, lecture_title))
                if course_lecture.date:
                    summary_blocks.append(paragraph_block(f"Date: {course_lecture.date}"))
                summary_blocks.extend(markdown_to_blocks(course_lecture.summary or "(empty)"))
        else:
            summary_blocks.append(paragraph_block("(empty)"))
        replace_page_content(client, total_summary_page_id, summary_blocks)
        replace_page_content(
            client,
            course_page_id,
            [
                heading_block(1, course_title),
                paragraph_block(f"Course ID: {course_id}"),
                paragraph_block(f"Teacher: {teacher or '(unknown)'}"),
                paragraph_block(f"Total summary page: {total_summary_page_url}"),
                paragraph_block("该课程的具体 lecture / summary / transcript / total_summary 子页面由自动同步脚本维护。"),
            ],
        )

    for lec in lectures:
        course_title = lec.course_title or lec.course_id
        lecture_title = lec.sub_title or lec.sub_id
        course_page_id = state.get_map("course_page", lec.course_id)
        course_page_url = f"https://www.notion.so/{course_page_id.replace('-', '')}" if course_page_id else ""

        lecture_page_id, lecture_page_url = ensure_child_page(
            client, state, "lecture_page", lec.sub_id, course_page_id, lecture_title
        )
        summary_page_id, summary_page_url = ensure_child_page(
            client, state, "summary_page", lec.sub_id, lecture_page_id, "Summary"
        )
        transcript_page_id, transcript_page_url = ensure_child_page(
            client, state, "transcript_page", lec.sub_id, lecture_page_id, "Transcript"
        )

        lecture_blocks = [
            heading_block(1, lecture_title),
            paragraph_block(f"Course: {course_title}"),
            paragraph_block(f"Course ID: {lec.course_id}"),
            paragraph_block(f"Sub ID: {lec.sub_id}"),
            paragraph_block(f"Date: {lec.date or '(unknown)'}"),
            paragraph_block(f"Teacher: {lec.teacher or '(unknown)'}"),
            paragraph_block(f"Status: {lecture_status(lec)}"),
            paragraph_block(f"Summary page: {summary_page_url}"),
            paragraph_block(f"Transcript page: {transcript_page_url}"),
        ]
        replace_page_content(client, lecture_page_id, lecture_blocks)
        replace_page_content(client, summary_page_id, markdown_to_blocks(lec.summary))
        replace_page_content(client, transcript_page_id, transcript_to_blocks(lec.transcript))

        urls = {
            "course_page": course_page_url,
            "lecture_page": lecture_page_url,
            "summary_page": summary_page_url,
            "transcript_page": transcript_page_url,
        }
        row_id = state.get_map("db_row", lec.sub_id)
        props = row_properties(lec, urls)
        if row_id:
            client.update_page_properties(row_id, props, archived=False)
            updated += 1
        else:
            row = client.create_database_page(db_id, props)
            state.set_map("db_row", lec.sub_id, row["id"])
            created += 1

        time.sleep(0.15)

    replace_page_content(
        client,
        root_id,
        [
            heading_block(1, ROOT_PAGE_TITLE),
            paragraph_block(f"Lecture database: {DATABASE_TITLE}"),
            paragraph_block(f"Course index page: https://www.notion.so/{courses_page_id.replace('-', '')}"),
            paragraph_block(f"Total lectures synced: {len(lectures)}"),
            paragraph_block(f"Total courses synced: {len(course_meta)}"),
            paragraph_block(f"Archived stale lecture-linked pages this run: {archived}"),
        ],
    )

    conn.commit()
    conn.close()
    print(f"notion sync done: lectures={len(lectures)} courses={len(course_meta)} created={created} updated={updated} archived={archived}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/icourse.db")
    parser.add_argument("--parent-page-id", default=os.getenv("NOTION_PARENT_PAGE_ID", ""))
    args = parser.parse_args()

    token = os.getenv("NOTION_TOKEN", "")
    if not token:
        print("NOTION_TOKEN missing", file=sys.stderr)
        return 2
    if not args.parent_page_id:
        print("NOTION_PARENT_PAGE_ID missing", file=sys.stderr)
        return 2
    sync(args.db, args.parent_page_id, token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
