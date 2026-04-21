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
_NOTION_EQUATION_MAX_CHARS = 1000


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


def _append_text_items(items: list[dict[str, Any]], text: str) -> None:
    for chunk in text_chunks(text, 1800):
        if not chunk:
            continue
        items.append({"type": "text", "text": {"content": chunk}})


def _is_escaped(text: str, index: int) -> bool:
    backslashes = 0
    i = index - 1
    while i >= 0 and text[i] == "\\":
        backslashes += 1
        i -= 1
    return backslashes % 2 == 1


def _find_inline_math_end(text: str, start: int) -> int:
    i = start
    while i < len(text):
        if text[i] == "$" and not _is_escaped(text, i):
            prev_is_dollar = i > 0 and text[i - 1] == "$"
            next_is_dollar = i + 1 < len(text) and text[i + 1] == "$"
            if not prev_is_dollar and not next_is_dollar:
                return i
        i += 1
    return -1


def _rich_text_with_inline_math(text: str) -> list[dict[str, Any]]:
    text = sanitize_notion_text(text)
    items: list[dict[str, Any]] = []
    pos = 0

    while pos < len(text):
        start = text.find("$", pos)
        if start == -1:
            _append_text_items(items, text[pos:])
            break

        if _is_escaped(text, start) or (start + 1 < len(text) and text[start + 1] == "$"):
            _append_text_items(items, text[pos:start + 1])
            pos = start + 1
            continue

        end = _find_inline_math_end(text, start + 1)
        if end == -1:
            _append_text_items(items, text[pos:])
            break

        expression = text[start + 1:end].strip()
        _append_text_items(items, text[pos:start])
        if expression and len(expression) <= _NOTION_EQUATION_MAX_CHARS:
            items.append({"type": "equation", "equation": {"expression": expression}})
        else:
            _append_text_items(items, text[start:end + 1])
        pos = end + 1

    return items or [{"type": "text", "text": {"content": ""}}]


def rich_text(text: str, *, parse_math: bool = False) -> list[dict[str, Any]]:
    if parse_math:
        return _rich_text_with_inline_math(text)

    items: list[dict[str, Any]] = []
    for chunk in text_chunks(text, 1800):
        if not chunk:
            continue
        items.append({"type": "text", "text": {"content": chunk}})
    return items or [{"type": "text", "text": {"content": ""}}]


def paragraph_block(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "paragraph", "paragraph": {"rich_text": rich_text(text, parse_math=True)}}


def heading_block(level: int, text: str) -> dict[str, Any]:
    key = {1: "heading_1", 2: "heading_2", 3: "heading_3"}[level]
    return {"object": "block", "type": key, key: {"rich_text": rich_text(text, parse_math=True)}}


def bulleted_block(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "bulleted_list_item", "bulleted_list_item": {"rich_text": rich_text(text, parse_math=True)}}


def numbered_block(text: str) -> dict[str, Any]:
    return {"object": "block", "type": "numbered_list_item", "numbered_list_item": {"rich_text": rich_text(text, parse_math=True)}}


def equation_block(expression: str) -> dict[str, Any]:
    expression = sanitize_notion_text(expression).strip()
    if not expression or len(expression) > _NOTION_EQUATION_MAX_CHARS:
        return paragraph_block(f"$${expression}$$")
    return {"object": "block", "type": "equation", "equation": {"expression": expression}}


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
    in_equation = False
    code_lines: list[str] = []
    equation_lines: list[str] = []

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

        if in_equation:
            if stripped.endswith("$$"):
                equation_lines.append(stripped[:-2].strip())
                blocks.append(equation_block("\n".join(part for part in equation_lines if part)))
                equation_lines = []
                in_equation = False
            else:
                equation_lines.append(line)
            continue

        if not stripped:
            continue
        if stripped.startswith("$$"):
            rest = stripped[2:].strip()
            if rest.endswith("$$") and len(rest) >= 2:
                blocks.append(equation_block(rest[:-2].strip()))
            else:
                in_equation = True
                if rest:
                    equation_lines.append(rest)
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
    if in_equation and equation_lines:
        blocks.append(equation_block("\n".join(equation_lines)))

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
            try:
                resp = self.session.request(method, url, json=json_body, timeout=120)
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt < 5:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise requests.RequestException(
                    f"{method} {path} failed after retries: {type(exc).__name__}: {exc}"
                ) from exc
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

    def query_database(
        self,
        database_id: str,
        *,
        filter_body: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        cursor = None
        while True:
            body: dict[str, Any] = {"page_size": 100}
            if filter_body:
                body["filter"] = filter_body
            if cursor:
                body["start_cursor"] = cursor
            data = self.request("POST", f"/databases/{database_id}/query", json_body=body)
            items.extend(data.get("results", []))
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
        return items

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


@dataclass
class RemoteRow:
    row_id: str
    sub_id: str
    course_id: str
    course_title: str
    sub_title: str
    date: str
    status: str
    summary_chars: int
    transcript_chars: int
    course_page_url: str
    lecture_page_url: str
    summary_page_url: str
    transcript_page_url: str

    @property
    def is_stable(self) -> bool:
        return (
            self.status in {"processed", "emailed"}
            or self.summary_chars > 0
            or self.transcript_chars > 0
        )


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
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS notion_known_lectures (
                sub_id TEXT PRIMARY KEY,
                course_id TEXT,
                sub_title TEXT,
                date TEXT,
                notion_row_id TEXT NOT NULL,
                status TEXT,
                summary_chars INTEGER DEFAULT 0,
                transcript_chars INTEGER DEFAULT 0,
                stable INTEGER DEFAULT 0,
                synced_at TEXT NOT NULL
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

    def replace_known_lectures(self, rows: list["RemoteRow"]) -> None:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with self.conn:
            self.conn.execute("DELETE FROM notion_known_lectures")
            self.conn.executemany(
                """
                INSERT INTO notion_known_lectures (
                    sub_id, course_id, sub_title, date, notion_row_id,
                    status, summary_chars, transcript_chars, stable, synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        row.sub_id,
                        row.course_id,
                        row.sub_title,
                        row.date,
                        row.row_id,
                        row.status,
                        row.summary_chars,
                        row.transcript_chars,
                        1 if row.is_stable else 0,
                        now,
                    )
                    for row in rows
                    if row.sub_id
                ],
            )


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


def _property_plain_text(prop: dict[str, Any] | None, key: str) -> str:
    if not prop:
        return ""
    items = prop.get(key, [])
    return "".join(item.get("plain_text", "") for item in items).strip()


def _property_number(prop: dict[str, Any] | None) -> int:
    if not prop:
        return 0
    value = prop.get("number")
    if value is None:
        return 0
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _property_select(prop: dict[str, Any] | None) -> str:
    if not prop:
        return ""
    select = prop.get("select")
    if not isinstance(select, dict):
        return ""
    return (select.get("name") or "").strip()


def _page_id_from_url(url: str) -> str:
    if not url:
        return ""
    match = re.search(r"([0-9a-fA-F]{32})(?:\?.*)?$", url)
    if not match:
        return ""
    raw = match.group(1).lower()
    return f"{raw[0:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:32]}"


def _remote_row_from_page(page: dict[str, Any]) -> RemoteRow:
    props = page.get("properties", {})
    return RemoteRow(
        row_id=page["id"],
        sub_id=_property_plain_text(props.get("Sub ID"), "rich_text"),
        course_id=_property_plain_text(props.get("Course ID"), "rich_text"),
        course_title=_property_plain_text(props.get("Course"), "rich_text"),
        sub_title=_property_plain_text(props.get("Lecture"), "rich_text"),
        date=_property_plain_text(props.get("Date"), "rich_text"),
        status=_property_select(props.get("Status")),
        summary_chars=_property_number(props.get("Summary Chars")),
        transcript_chars=_property_number(props.get("Transcript Chars")),
        course_page_url=(props.get("Course Page", {}).get("url") or "").strip(),
        lecture_page_url=(props.get("Lecture Page", {}).get("url") or "").strip(),
        summary_page_url=(props.get("Summary Page", {}).get("url") or "").strip(),
        transcript_page_url=(props.get("Transcript Page", {}).get("url") or "").strip(),
    )


def fetch_remote_rows(client: NotionClient, database_id: str) -> list[RemoteRow]:
    return [_remote_row_from_page(page) for page in client.query_database(database_id)]


def _remote_row_rank(row: RemoteRow) -> tuple[int, int, int, int, str]:
    status_rank = {"emailed": 3, "processed": 2, "pending": 1, "error": 0}.get(row.status, 0)
    url_count = sum(
        1
        for value in (
            row.course_page_url,
            row.lecture_page_url,
            row.summary_page_url,
            row.transcript_page_url,
        )
        if value
    )
    return (
        1 if row.is_stable else 0,
        row.summary_chars + row.transcript_chars,
        status_rank,
        url_count,
        row.row_id,
    )


def dedupe_remote_rows(
    client: NotionClient,
    rows: list[RemoteRow],
) -> tuple[list[RemoteRow], int]:
    rows_by_sub_id: dict[str, list[RemoteRow]] = {}
    passthrough: list[RemoteRow] = []
    for row in rows:
        if row.sub_id:
            rows_by_sub_id.setdefault(row.sub_id, []).append(row)
        else:
            passthrough.append(row)

    deduped: list[RemoteRow] = list(passthrough)
    archived = 0
    for sub_id, group in rows_by_sub_id.items():
        group.sort(key=_remote_row_rank, reverse=True)
        keeper = group[0]
        deduped.append(keeper)
        for duplicate in group[1:]:
            try:
                client.archive_page(duplicate.row_id)
                archived += 1
                print(
                    f"[Notion] Archived duplicate database row for sub_id={sub_id}: "
                    f"{duplicate.row_id} -> keep {keeper.row_id}"
                )
            except Exception as exc:  # noqa: BLE001
                print(
                    f"warning: failed to archive duplicate notion row {duplicate.row_id}: {exc}",
                    file=sys.stderr,
                )
    return deduped, archived


def seed_state_from_remote_rows(
    state: SyncState,
    rows: list[RemoteRow],
    current_sub_ids: set[str],
) -> None:
    current_course_ids: set[str] = set()
    for row in rows:
        if row.sub_id not in current_sub_ids:
            continue
        current_course_ids.add(row.course_id)
        state.set_map("db_row", row.sub_id, row.row_id)

        lecture_page_id = _page_id_from_url(row.lecture_page_url)
        if lecture_page_id:
            state.set_map("lecture_page", row.sub_id, lecture_page_id)

        summary_page_id = _page_id_from_url(row.summary_page_url)
        if summary_page_id:
            state.set_map("summary_page", row.sub_id, summary_page_id)

        transcript_page_id = _page_id_from_url(row.transcript_page_url)
        if transcript_page_id:
            state.set_map("transcript_page", row.sub_id, transcript_page_id)

    for row in rows:
        if row.course_id not in current_course_ids:
            continue
        course_page_id = _page_id_from_url(row.course_page_url)
        if course_page_id:
            state.set_map("course_page", row.course_id, course_page_id)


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
        if child.get("archived"):
            continue
        if child.get("type") in {"child_page", "child_database"}:
            continue
        try:
            client.archive_block(child["id"])
        except requests.HTTPError as exc:
            if "Can't edit block that is archived" in str(exc):
                continue
            raise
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
    remote_rows = fetch_remote_rows(client, db_id)
    remote_rows, remote_duplicates_archived = dedupe_remote_rows(client, remote_rows)
    state.replace_known_lectures(remote_rows)
    seed_state_from_remote_rows(state, remote_rows, current_sub_ids)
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
            paragraph_block(f"Archived duplicate database rows this run: {remote_duplicates_archived}"),
        ],
    )

    conn.commit()
    conn.close()
    print(
        "notion sync done: "
        f"lectures={len(lectures)} "
        f"courses={len(course_meta)} "
        f"created={created} "
        f"updated={updated} "
        f"archived={archived} "
        f"deduped_rows={remote_duplicates_archived}"
    )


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
