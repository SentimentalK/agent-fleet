#!/usr/bin/env python3
"""Publish one Orca host's items and live worker state to the fleet board.

Each Orca host runs this independently. The payload is keyed by host on the
server, so two machines never overwrite each other's cards. Read-only: this
script never mutates Orca Items.

Usage:
  sync_board.py [--url URL] [--host-id ID] [--host-label LABEL] [--bot NAME]
                [--interval-seconds N] [--dry-run] [--include-events]
                [--push-vm] [--quiet-ok] [--timeout SEC] [--orca-cmd PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from cooldown import default_state_dir  # noqa: E402
from probe import load_yaml  # noqa: E402

STATUSES = ("needs_you", "in_progress", "waiting", "planned", "done", "canceled")
DEFAULT_BOT = "Chief Of Staff"
HOST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
PR_REF_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)#(?P<number>\d+)$")
PR_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)")
TAG_RE = re.compile(r"^\s*\[([A-Za-z0-9][A-Za-z0-9._-]{0,63})\]")
GITHUB_PR_URL = "https://github.com/{owner}/{repo}/pull/{number}"

DETAIL_SCHEMA_VERSION = 1
DETAIL_MAX_EVENTS = 500
DETAIL_MAX_REFERENCES = 200
DETAIL_MAX_MEDIA = 100
DETAIL_MAX_TEXT = 32000
CACHE_VERSION = 2
DEFAULT_MEDIA_MAX_WIDTH = 1600
DEFAULT_MEDIA_WEBP_QUALITY = 82
DEFAULT_MEDIA_MAX_BYTES = 5 * 1024 * 1024

DELIVERY_HEADING_RE = re.compile(r"(?im)^#{1,4}\s*(delivery report|交付汇报)\b")
DELIVERY_PART_MARKERS = ("①", "②", "③", "④", "⑤")
DELIVERY_PART_WORDS = ("原始目标", "交付物", "客观证据", "遗留风险")
URL_RE = re.compile(r"https?://[^\s<>\"'`\\]+")
MEDIA_ARTIFACT_RE = re.compile(r"^[0-9a-f]{64}\.(?:webp|png|jpg|gif)$")
URL_TRAILING_PUNCT = ".,;:!?)]}）)」』"
IMAGE_MIMES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
}


class ConfigError(Exception):
    """Bad configuration or payload; exit code 2."""


# ---------------------------------------------------------------- primitives


def ms_to_rfc3339(value: Any) -> Optional[str]:
    """Convert Orca epoch milliseconds to RFC 3339 UTC seconds."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        if not re.fullmatch(r"-?\d+(?:\.\d+)?", value):
            return None
    try:
        millis = float(value)
    except (TypeError, ValueError):
        return None
    if millis != millis or millis in (float("inf"), float("-inf")):
        return None
    try:
        dt = datetime.fromtimestamp(millis / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def now_rfc3339() -> str:
    return datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sanitize_url(value: Any) -> Optional[str]:
    """Return an absolute http(s) URL that Go's model.ValidHTTPURL also accepts.

    Go's url.Parse rejects backslashes in the host name and control characters
    anywhere, so both are rejected here before a URL can reach the wire.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or "\\" in raw or any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        return None
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if not parsed.hostname:
        return None
    return raw


def clip_bytes(text: Any, limit: int) -> str:
    """Truncate to a UTF-8 byte budget without splitting a multibyte character.

    Go caps model strings with len(), which is bytes; slicing Python str by
    characters lets CJK text exceed those caps and trigger HTTP 400.
    """
    raw = str(text or "")
    encoded = raw.encode("utf-8")
    if len(encoded) <= limit:
        return raw
    return encoded[: max(0, limit)].decode("utf-8", errors="ignore")


def text_of(value: Any) -> Optional[str]:
    """Flatten common Orca text shapes (str / {"text": ...} / {"note": ...})."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, Mapping):
        for key in ("text", "note", "summary", "body", "message", "prompt", "title"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate.strip()
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def sanitize_host_id(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    text = re.sub(r"[^a-z0-9_-]+", "-", text)
    text = re.sub(r"-{2,}", "-", text).strip("-_")
    text = text[:32].strip("-_")
    if not text or not text[0].isalnum():
        return "host"
    return text


def parse_result(payload: Any) -> Dict[str, Any]:
    """Accept both raw result objects and the CLI {ok,result} envelope."""
    if isinstance(payload, Mapping):
        inner = payload.get("result")
        if isinstance(inner, Mapping):
            return dict(inner)
        return dict(payload)
    return {}


# ---------------------------------------------------------------- orca calls


def make_runner(orca_cmd: Optional[str] = None, timeout: float = 15.0) -> Callable[[Sequence[str]], Any]:
    command = orca_cmd or os.environ.get("ORCA_CLI_COMMAND") or "orca"

    def run_json(args: Sequence[str]) -> Any:
        full = [command, *args, "--json"]
        proc = subprocess.run(
            full,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            raise ConfigError(
                f"command failed ({proc.returncode}): {' '.join(full)}"
                + (f": {detail[-1]}" if detail else "")
            )
        try:
            return json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"invalid JSON from {' '.join(full)}: {exc}") from exc

    return run_json


def fetch_item_pages(
    run_json: Callable[[Sequence[str]], Any],
    bot: str,
    page_limit: int = 100,
    max_pages: int = 100,
) -> List[Dict[str, Any]]:
    """Follow nextCursor until every item page is fetched."""
    items: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    seen_cursors: set[str] = set()
    for _ in range(max_pages):
        args = ["bot", "item", "list", "--bot", bot, "--all", "--limit", str(page_limit)]
        if cursor:
            args.extend(["--cursor", cursor])
        result = parse_result(run_json(args))
        batch = result.get("items")
        if isinstance(batch, list):
            items.extend(item for item in batch if isinstance(item, Mapping))
        next_cursor = result.get("nextCursor") or result.get("next_cursor")
        if not next_cursor:
            break
        if not isinstance(next_cursor, str) or next_cursor in seen_cursors:
            break
        seen_cursors.add(next_cursor)
        cursor = next_cursor
    return items


def fetch_workers(
    run_json: Callable[[Sequence[str]], Any],
) -> Tuple[List[Dict[str, Any]], bool]:
    """Best-effort live worker probe; a failure must not block item sync."""
    try:
        payload = run_json(
            ["orchestration", "worker-list", "--terminal-state", "active", "--include-remote"]
        )
    except (ConfigError, OSError, subprocess.SubprocessError, ValueError):
        return [], False
    result = parse_result(payload)
    workers = result.get("workers")
    if not isinstance(workers, list):
        return [], False
    return [w for w in workers if isinstance(w, Mapping)], True


# ---------------------------------------------------------------- normalization


def _pr_parts(link: Mapping[str, Any]) -> Optional[Tuple[str, str, str]]:
    pr = link.get("pr")
    if isinstance(pr, Mapping):
        repo = pr.get("repo")
        number = pr.get("number")
        if isinstance(repo, str) and "/" in repo and number is not None:
            owner, name = repo.split("/", 1)
            return owner, name, str(number)
        url = pr.get("url")
        if isinstance(url, str):
            match = PR_URL_RE.match(url)
            if match:
                return match.group(1), match.group(2), match.group(3)
    ref = str(link.get("ref") or "")
    match = PR_REF_RE.match(ref)
    if match:
        return match.group("owner"), match.group("repo"), match.group("number")
    url = link.get("url")
    if isinstance(url, str):
        match = PR_URL_RE.match(url)
        if match:
            return match.group(1), match.group(2), match.group(3)
    return None


def _normalize_report(link: Mapping[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    report = link.get("report")
    if isinstance(report, Mapping):
        subject = text_of(report.get("subject"))
        body = text_of(report.get("body"))
        return subject, body
    return text_of(link.get("reportSubject")), text_of(link.get("reportBody"))


def normalize_link(
    raw: Mapping[str, Any],
    worker_index: Mapping[str, Mapping[str, Any]],
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    kind = str(raw.get("kind") or "").strip().lower()
    ref = str(raw.get("ref") or "").strip()
    url = sanitize_url(raw.get("url"))
    if not url and kind == "pr":
        parts = _pr_parts(raw)
        if parts:
            url = GITHUB_PR_URL.format(owner=parts[0], repo=parts[1], number=parts[2])
    worker = worker_index.get(ref) if kind == "dispatch" and ref else None
    is_live = bool(worker and str(worker.get("liveness") or "").lower() == "live")
    agent = text_of(raw.get("agent")) or text_of(worker.get("agent") if worker else None)
    host = text_of(raw.get("host")) or text_of(worker.get("host") if worker else None)
    started = ms_to_rfc3339(raw.get("startedAt") or raw.get("started_at"))
    if not started and worker:
        started = ms_to_rfc3339(worker.get("startedAt") or worker.get("started_at"))
    report_subject, report_body = _normalize_report(raw)
    link = {
        "kind": clip_bytes(kind or "link", 32),
        "ref": clip_bytes(ref, 512),
        "title": clip_bytes(text_of(raw.get("title")) or ref, 500),
        "url": url,
        "state": text_of(raw.get("state")) or (text_of(worker.get("state")) if worker else None),
        "is_live": is_live,
        "agent": agent,
        "host": host,
        "started_at": started,
        "settled_at": ms_to_rfc3339(raw.get("settledAt") or raw.get("settled_at")),
        "report_subject": report_subject,
        "report_body": report_body,
    }
    active = None
    if is_live:
        active = {
            "dispatch_id": ref,
            "agent": agent or "unknown",
            "host": host or "unknown",
            "started_at": started,
        }
    return link, active


def infer_projects(
    raw: Mapping[str, Any],
    project_rules: Optional[Mapping[str, Any]] = None,
) -> List[str]:
    projects: List[str] = []
    haystack = " ".join(
        filter(
            None,
            [
                text_of(raw.get("title")),
                text_of(raw.get("description")),
                text_of(raw.get("doneMeans") or raw.get("done_means")),
            ],
        )
    ).lower()

    if project_rules:
        for project in sorted(project_rules):
            keywords = project_rules.get(project)
            if isinstance(keywords, str):
                keywords = [keywords]
            if not isinstance(keywords, list):
                continue
            for keyword in keywords:
                token = str(keyword).strip().lower()
                if token and token in haystack:
                    projects.append(str(project))
                    break

    title = text_of(raw.get("title")) or ""
    tag_match = TAG_RE.match(title)
    if tag_match:
        projects.append(tag_match.group(1))

    links = raw.get("links")
    if isinstance(links, list):
        for link in links:
            if not isinstance(link, Mapping):
                continue
            if str(link.get("kind") or "").lower() == "pr":
                parts = _pr_parts(link)
                if parts:
                    projects.append(parts[1])

    cleaned = sorted({clip_bytes(p.strip().lower(), 64) for p in projects if p and p.strip()})
    return cleaned or ["general"]


def recompute_counts(items: Iterable[Mapping[str, Any]]) -> Dict[str, int]:
    counts = {status: 0 for status in STATUSES}
    total = 0
    for item in items:
        status = str(item.get("status") or "")
        if status in counts:
            counts[status] += 1
        total += 1
    counts["total"] = total
    return counts


def _latest_summary(
    question: Optional[str],
    wait_note: Optional[str],
    links: List[Dict[str, Any]],
    close_note: Optional[str],
) -> Optional[str]:
    if question:
        return question
    if wait_note:
        return wait_note

    def sort_key(link: Dict[str, Any]) -> str:
        return str(link.get("started_at") or "")

    dispatches = [link for link in links if link.get("kind") == "dispatch"]
    dispatches.sort(key=sort_key, reverse=True)
    for link in dispatches:
        if link.get("report_subject"):
            return link["report_subject"]
    for link in dispatches:
        if link.get("is_live") and link.get("title"):
            return link["title"]
    return close_note


def normalize_item(
    raw: Mapping[str, Any],
    worker_index: Mapping[str, Mapping[str, Any]],
    project_rules: Optional[Mapping[str, Any]] = None,
    include_events: bool = False,
) -> Optional[Dict[str, Any]]:
    uid = str(raw.get("uid") or raw.get("id") or "").strip()
    title = text_of(raw.get("title"))
    if not uid or not title:
        return None

    status = str(raw.get("status") or "planned").strip().lower().replace("-", "_")
    if status not in STATUSES:
        status = "planned"

    links: List[Dict[str, Any]] = []
    active_workers: List[Dict[str, Any]] = []
    raw_links = raw.get("links")
    if isinstance(raw_links, list):
        for raw_link in raw_links:
            if not isinstance(raw_link, Mapping):
                continue
            link, active = normalize_link(raw_link, worker_index)
            links.append(link)
            if active:
                active_workers.append(active)

    question = text_of(raw.get("question"))
    wait_note = text_of(raw.get("wait")) or text_of(raw.get("waitNote"))
    close_note = text_of(raw.get("closeNote") or raw.get("close_note"))

    comments: List[Dict[str, Any]] = []
    if include_events:
        for source_key in ("recentComments", "recent_comments", "comments", "events"):
            raw_comments = raw.get(source_key)
            if not isinstance(raw_comments, list):
                continue
            for comment in raw_comments[:5]:
                if not isinstance(comment, Mapping):
                    continue
                body = text_of(comment.get("body")) or text_of(comment.get("text")) or text_of(comment.get("message"))
                if not body:
                    continue
                comments.append(
                    {
                        "author": clip_bytes(text_of(comment.get("author")) or text_of(comment.get("actor")) or "unknown", 128),
                        "body": clip_bytes(body, 4000),
                        "created_at": ms_to_rfc3339(comment.get("createdAt") or comment.get("created_at")),
                    }
                )
            break

    number = raw.get("number")
    try:
        number = int(number) if number is not None else 0
    except (TypeError, ValueError):
        number = 0
    version = raw.get("version")
    try:
        version = int(version) if version is not None else 0
    except (TypeError, ValueError):
        version = 0

    return {
        "uid": clip_bytes(uid, 128),
        "number": max(0, number),
        "title": clip_bytes(title, 500),
        "description": clip_bytes(text_of(raw.get("description")) or "", 20000),
        "done_means": clip_bytes(text_of(raw.get("doneMeans") or raw.get("done_means")) or "", 5000),
        "status": status,
        "projects": infer_projects(raw, project_rules),
        "question": question,
        "wait_note": wait_note,
        "close_note": close_note,
        "live_activity": {
            "is_working": bool(active_workers),
            "active_count": len(active_workers),
            "active_workers": active_workers,
            "latest_summary": _latest_summary(question, wait_note, links, close_note),
        },
        "links": links,
        "recent_comments": comments,
        "version": max(0, version),
        "created_at": ms_to_rfc3339(raw.get("createdAt") or raw.get("created_at")),
        "updated_at": ms_to_rfc3339(raw.get("updatedAt") or raw.get("updated_at")),
        "last_activity_at": ms_to_rfc3339(raw.get("lastActivityAt") or raw.get("last_activity_at")),
        "closed_at": ms_to_rfc3339(raw.get("closedAt") or raw.get("closed_at")),
    }


def build_payload(
    raw_items: Iterable[Mapping[str, Any]],
    workers: Iterable[Mapping[str, Any]],
    *,
    host_id: str,
    host_label: Optional[str] = None,
    bot_name: str = DEFAULT_BOT,
    synced_at_utc: Optional[str] = None,
    sync_interval_seconds: int = 180,
    worker_probe_ok: bool = True,
    project_rules: Optional[Mapping[str, Any]] = None,
    exclude_title_regex: Optional[str] = None,
    include_events: bool = False,
) -> Dict[str, Any]:
    host_id = sanitize_host_id(host_id)
    pattern = None
    if exclude_title_regex:
        try:
            pattern = re.compile(exclude_title_regex)
        except re.error as exc:
            raise ConfigError(f"invalid exclude_title_regex: {exc}") from exc

    worker_index: Dict[str, Mapping[str, Any]] = {}
    worker_list = list(workers)
    for worker in worker_list:
        dispatch_id = worker.get("dispatchId") or worker.get("dispatch_id")
        if isinstance(dispatch_id, str) and dispatch_id:
            worker_index[dispatch_id] = worker

    items: List[Dict[str, Any]] = []
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            continue
        if pattern and pattern.search(str(raw.get("title") or "")):
            continue
        item = normalize_item(raw, worker_index, project_rules, include_events)
        if item:
            items.append(item)

    active_total = sum(
        1
        for worker in worker_list
        if str(worker.get("liveness") or "").lower() == "live"
    )
    return {
        "schema_version": 1,
        "host_id": host_id,
        "host_label": (host_label or host_id)[:64],
        "bot_name": bot_name[:128],
        "synced_at_utc": synced_at_utc or now_rfc3339(),
        "sync_interval_seconds": max(0, int(sync_interval_seconds)),
        "worker_probe_ok": bool(worker_probe_ok),
        "active_workers_total": active_total,
        "counts": recompute_counts(items),
        "items": items,
    }


# ---------------------------------------------------------------- local cache


def _empty_cache(host_id: str) -> Dict[str, Any]:
    return {
        "cache_version": CACHE_VERSION,
        "host_id": sanitize_host_id(host_id),
        "items": {},
        "media_cache": {},
    }


def resolve_cache_path(
    args_cache: Optional[str],
    env: Mapping[str, str],
    host_id: str,
    state_dir: Optional[Path] = None,
) -> Path:
    raw = (args_cache or env.get("FLEET_SYNC_CACHE_FILE") or "").strip()
    if raw:
        return Path(raw).expanduser()
    base = state_dir
    if base is None:
        env_dir = (env.get("FLEET_STATE_DIR") or "").strip()
        base = Path(env_dir).expanduser() if env_dir else default_state_dir(REPO_ROOT)
    return Path(base) / "sync-board-cache" / (sanitize_host_id(host_id) + ".json")


def load_cache(path: Path, host_id: str, warn: Callable[[str], None] = lambda _msg: None) -> Dict[str, Any]:
    if not path.is_file():
        return _empty_cache(host_id)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        warn(f"ignoring unreadable sync cache {path}: {exc}")
        return _empty_cache(host_id)
    if not isinstance(payload, Mapping) or payload.get("cache_version") != CACHE_VERSION:
        warn(f"ignoring incompatible sync cache {path}")
        return _empty_cache(host_id)
    if sanitize_host_id(payload.get("host_id")) != sanitize_host_id(host_id):
        warn(f"ignoring sync cache for another host: {path}")
        return _empty_cache(host_id)
    items = payload.get("items")
    media_cache = payload.get("media_cache")
    return {
        "cache_version": CACHE_VERSION,
        "host_id": sanitize_host_id(host_id),
        "items": dict(items) if isinstance(items, Mapping) else {},
        "media_cache": dict(media_cache) if isinstance(media_cache, Mapping) else {},
    }


def save_cache(path: Path, cache: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(cache, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- media bytes


def detect_image_bytes(data: bytes) -> Tuple[Optional[str], Optional[str]]:
    if len(data) >= 8 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png", "png"
    if len(data) >= 3 and data[:3] == b"\xff\xd8\xff":
        return "image/jpeg", "jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    if len(data) >= 6 and data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif", "gif"
    return None, None


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sanitize_media_name(raw: Any, fallback: str = "attachment") -> str:
    text = str(raw or "").replace("\\", "/").split("/")[-1].strip()
    text = "".join(ch for ch in text if ord(ch) >= 0x20 and ch not in '";')
    text = text.strip(". ")
    if len(text.encode("utf-8")) > 120:
        stem, dot, ext = text.rpartition(".")
        if dot and len(ext.encode("utf-8")) <= 16:
            text = clip_bytes(stem, 120 - len(ext.encode("utf-8")) - 1) + "." + ext
        else:
            text = clip_bytes(text, 120)
        text = text.strip(". ")
    return text or fallback


def image_dimensions(data: bytes) -> Optional[Tuple[int, int]]:
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n":
        return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        chunk = data[12:16]
        if chunk == b"VP8X" and len(data) >= 30:
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
            return width, height
        if chunk == b"VP8 " and len(data) >= 30:
            width = int.from_bytes(data[26:28], "little") & 0x3FFF
            height = int.from_bytes(data[28:30], "little") & 0x3FFF
            return width, height
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
        index = 2
        while index + 9 < len(data):
            if data[index] != 0xFF:
                index += 1
                continue
            marker = data[index + 1]
            index += 2
            if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                continue
            length = int.from_bytes(data[index : index + 2], "big")
            if length < 2:
                return None
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                if index + 7 <= len(data):
                    height = int.from_bytes(data[index + 3 : index + 5], "big")
                    width = int.from_bytes(data[index + 5 : index + 7], "big")
                    return width, height
                return None
            index += length
    return None


def _compress_with_pillow(data: bytes, max_width: int, quality: int) -> Optional[bytes]:
    try:
        from PIL import Image  # type: ignore
    except Exception:
        return None
    try:
        with Image.open(io.BytesIO(data)) as img:
            if getattr(img, "n_frames", 1) > 1:
                return None
            width, height = img.size
            if width > max_width:
                target = (max_width, max(1, round(height * max_width / width)))
                img = img.resize(target, Image.LANCZOS)
            has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
            img = img.convert("RGBA" if has_alpha else "RGB")
            out = io.BytesIO()
            img.save(out, format="WEBP", quality=int(quality), method=4)
            encoded = out.getvalue()
            if detect_image_bytes(encoded)[0] != "image/webp":
                return None
            return encoded
    except Exception:
        return None


def _compress_with_cwebp(data: bytes, max_width: int, quality: int) -> Optional[bytes]:
    binary = shutil.which("cwebp")
    if not binary:
        return None
    with tempfile.TemporaryDirectory(prefix="fleet-cwebp-") as tmp:
        source = Path(tmp) / "input"
        target = Path(tmp) / "output.webp"
        source.write_bytes(data)
        command = [binary, "-quiet", "-q", str(int(quality)), "-m", "4"]
        dims = image_dimensions(data)
        if dims and dims[0] > max_width:
            command.extend(["-resize", str(int(max_width)), "0"])
        command.extend([str(source), "-o", str(target)])
        try:
            proc = subprocess.run(command, capture_output=True, timeout=60, check=False)
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or not target.is_file():
            return None
        try:
            encoded = target.read_bytes()
        except OSError:
            return None
        if detect_image_bytes(encoded)[0] != "image/webp":
            return None
        return encoded


def optimize_media_bytes(
    data: bytes,
    name: str,
    *,
    max_width: int = DEFAULT_MEDIA_MAX_WIDTH,
    quality: int = DEFAULT_MEDIA_WEBP_QUALITY,
    compress_enabled: bool = True,
) -> Tuple[bytes, str, str]:
    """Return the bytes, mime, and filename to upload.

    Compression is strictly best-effort and only used when it produces fewer
    bytes than the original file. GIFs stay untouched (animation preservation).
    """
    mime, ext = detect_image_bytes(data)
    safe_name = sanitize_media_name(name, fallback="attachment." + (ext or "bin"))
    if not mime or mime == "image/gif" or not compress_enabled:
        return data, mime or "application/octet-stream", safe_name
    encoded = _compress_with_pillow(data, max_width, quality)
    if not encoded:
        encoded = _compress_with_cwebp(data, max_width, quality)
    if not encoded or len(encoded) >= len(data):
        return data, mime, safe_name
    stem = safe_name.rsplit(".", 1)[0] if "." in safe_name else safe_name
    return encoded, "image/webp", sanitize_media_name(stem + ".webp", fallback="attachment.webp")


def _media_artifact_dir(cache_path: Path) -> Path:
    return cache_path.parent / "media"


def prepare_local_image(
    raw_path: Any,
    *,
    max_width: int,
    quality: int,
    compress_enabled: bool,
    max_bytes: int,
    media_cache: Optional[Dict[str, Any]] = None,
    artifact_dir: Optional[Path] = None,
    declared_bytes: int = 0,
    fallback_name: str = "",
) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
    """Hash/optimize one local attachment.

    Returns (wire MediaRef, local cache entry or None). Local absolute paths
    never appear in the wire ref.
    """
    if not isinstance(raw_path, str) or not raw_path.strip():
        return {"sha256": "", "name": sanitize_media_name(fallback_name), "bytes": max(0, int(declared_bytes or 0)), "available": False, "note": "missing local file"}, None
    path = Path(raw_path).expanduser()
    name = sanitize_media_name(fallback_name or path.name, fallback=path.name or "attachment")
    try:
        stat = path.stat()
    except OSError:
        return {"sha256": "", "name": name, "bytes": max(0, int(declared_bytes or 0)), "available": False, "note": "missing local file"}, None
    if not path.is_file():
        return {"sha256": "", "name": name, "bytes": max(0, int(declared_bytes or 0)), "available": False, "note": "not a regular file"}, None
    if stat.st_size == 0:
        return {"sha256": "", "name": name, "bytes": 0, "available": False, "note": "empty file"}, None

    key = str(path.resolve())
    signature = {
        "source_mtime_ns": stat.st_mtime_ns,
        "source_size": stat.st_size,
        "max_width": int(max_width),
        "quality": int(quality),
        "compress_enabled": bool(compress_enabled),
    }
    cached = media_cache.get(key) if media_cache is not None else None
    if isinstance(cached, Mapping) and all(cached.get(k) == v for k, v in signature.items()):
        upload_path = str(cached.get("upload_path") or "")
        if upload_path and Path(upload_path).is_file():
            local = {
                "path": key,
                "name": str(cached.get("name") or name),
                "bytes": int(cached.get("bytes") or 0),
                "mime": str(cached.get("mime") or "application/octet-stream"),
                "upload_path": upload_path,
                **signature,
            }
            ref = {
                "sha256": str(cached.get("sha256") or ""),
                "name": local["name"],
                "mime": local["mime"],
                "bytes": local["bytes"],
                "available": True,
            }
            return ref, local

    try:
        original = path.read_bytes()
    except OSError:
        return {"sha256": "", "name": name, "bytes": max(0, int(declared_bytes or 0)), "available": False, "note": "unreadable file"}, None
    mime, _ext = detect_image_bytes(original)
    if not mime:
        return {"sha256": "", "name": name, "bytes": max(0, int(declared_bytes or 0)), "available": False, "note": "unsupported image format"}, None

    upload, upload_mime, upload_name = optimize_media_bytes(
        original, name, max_width=max_width, quality=quality, compress_enabled=compress_enabled
    )
    if len(upload) > max_bytes:
        return {"sha256": "", "name": upload_name, "bytes": len(upload), "available": False, "note": "exceeds max media bytes"}, None
    digest = sha256_bytes(upload)
    upload_path = key
    if upload is not original:
        if artifact_dir is None:
            artifact_dir = path.parent
        artifact_dir = Path(artifact_dir)
        artifact = artifact_dir / (digest + ".webp")
        if not artifact.is_file():
            artifact.parent.mkdir(parents=True, exist_ok=True)
            tmp = artifact.with_name(artifact.name + ".tmp")
            tmp.write_bytes(upload)
            os.replace(tmp, artifact)
        upload_path = str(artifact)
    local = {
        "path": key,
        "upload_path": upload_path,
        "name": upload_name,
        "bytes": len(upload),
        "mime": upload_mime,
        **signature,
    }
    if media_cache is not None:
        media_cache[key] = {
            **signature,
            "sha256": digest,
            "mime": upload_mime,
            "bytes": len(upload),
            "name": upload_name,
            "upload_path": upload_path,
        }
    ref = {"sha256": digest, "name": upload_name, "mime": upload_mime, "bytes": len(upload), "available": True}
    return ref, local


# ---------------------------------------------------------------- detail normalization


def _int_or(value: Any, fallback: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return fallback


def _clip(text: Optional[str], limit: int = DETAIL_MAX_TEXT) -> str:
    return clip_bytes(text, limit)


def normalize_actor(actor: Any, bot_name: str, owner_name: str) -> Tuple[str, str]:
    if not isinstance(actor, Mapping):
        return "unknown", "Unknown"
    kind = str(actor.get("kind") or "unknown").lower()
    if kind == "bot":
        return "bot", clip_bytes(owner_name or bot_name or "Bot", 128)
    if kind == "owner":
        return "owner", "Owner"
    if kind == "orca":
        return "orca", "Orca"
    return clip_bytes(kind, 16), clip_bytes(kind.capitalize() or "Unknown", 128)


def normalize_ask(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, Mapping):
        return None
    questions: List[Dict[str, Any]] = []
    raw_questions = raw.get("questions")
    if isinstance(raw_questions, list):
        for question in raw_questions[:20]:
            if not isinstance(question, Mapping):
                continue
            options: List[str] = []
            raw_options = question.get("options")
            if isinstance(raw_options, list):
                for option in raw_options[:20]:
                    if isinstance(option, Mapping):
                        label = text_of(option.get("label"))
                    else:
                        label = text_of(option)
                    if label:
                        options.append(clip_bytes(label, 500))
            recommended = question.get("recommended")
            recommended_int: Optional[int]
            if isinstance(recommended, bool) or recommended is None:
                recommended_int = None
            else:
                try:
                    recommended_int = int(recommended)
                except (TypeError, ValueError):
                    recommended_int = None
            if recommended_int is not None and not 0 <= recommended_int < len(options):
                recommended_int = None
            prompt = text_of(question.get("prompt")) or ""
            questions.append({"prompt": clip_bytes(prompt, 2000), "options": options, "recommended": recommended_int})
    return {"context": clip_bytes(text_of(raw.get("context")) or "", 4000), "questions": questions}


def extract_urls(text: str) -> List[str]:
    out: List[str] = []
    seen = set()
    for match in URL_RE.findall(text or ""):
        candidate = match
        while candidate and candidate[-1] in URL_TRAILING_PUNCT:
            candidate = candidate[:-1]
        opens = candidate.count("(")
        closes = candidate.count(")")
        while candidate.endswith(")") and closes > opens:
            candidate = candidate[:-1]
            closes -= 1
        url = sanitize_url(candidate)
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out


def classify_reference(url: str, label_hint: Optional[str] = None, kind_hint: Optional[str] = None) -> Optional[Dict[str, str]]:
    safe = sanitize_url(url)
    if not safe:
        return None
    parsed = urllib.parse.urlsplit(safe)
    if parsed.netloc.lower() == "github.com":
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 4 and parts[2] == "pull":
            return {"kind": "github_pr", "label": clip_bytes(f"{parts[0]}/{parts[1]}#{parts[3]}", 500), "url": safe}
        if len(parts) >= 4 and parts[2] == "commit":
            return {"kind": "github_commit", "label": clip_bytes(f"{parts[0]}/{parts[1]}@{parts[3][:7]}", 500), "url": safe}
        if len(parts) >= 5 and parts[2] == "releases" and parts[3] == "tag":
            return {"kind": "github_tag", "label": clip_bytes(f"{parts[0]}/{parts[1]}@{'/'.join(parts[4:])}", 500), "url": safe}
    kind = "live_url" if kind_hint == "live_url" else "url"
    label = clip_bytes(label_hint or safe, 500)
    return {"kind": kind, "label": label, "url": safe}


def build_references(item: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> List[Dict[str, str]]:
    refs: List[Dict[str, str]] = []
    seen = set()

    def push(ref: Optional[Dict[str, str]]) -> None:
        if not ref or not ref.get("url") or ref["url"] in seen:
            return
        seen.add(ref["url"])
        refs.append(ref)

    raw_links = item.get("links")
    if isinstance(raw_links, list):
        for link in raw_links:
            if not isinstance(link, Mapping):
                continue
            hint_kind = "live_url" if str(link.get("kind") or "").lower() == "url" else None
            push(classify_reference(str(link.get("url") or ""), text_of(link.get("title")), hint_kind))
            if str(link.get("kind") or "").lower() == "pr" or link.get("pr"):
                parts = _pr_parts(link)
                if parts:
                    push({"kind": "github_pr", "label": f"{parts[0]}/{parts[1]}#{parts[2]}", "url": GITHUB_PR_URL.format(owner=parts[0], repo=parts[1], number=parts[2])})

    texts = [
        text_of(item.get("description")) or "",
        text_of(item.get("doneMeans") or item.get("done_means")) or "",
        text_of(item.get("closeNote") or item.get("close_note")) or "",
    ]
    for event in events:
        if event.get("kind") == "commented":
            texts.append(event.get("text") or "")
    for text in texts:
        for url in extract_urls(text):
            push(classify_reference(url))
    return refs[:DETAIL_MAX_REFERENCES]


def _explicit_delivery_report(text: str) -> bool:
    if DELIVERY_HEADING_RE.search(text):
        return True
    markers = sum(1 for marker in DELIVERY_PART_MARKERS if marker in text)
    if markers >= 3:
        return True
    words = sum(1 for word in DELIVERY_PART_WORDS if word in text)
    return words >= 3


def build_delivery_report(item: Mapping[str, Any], events: Sequence[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    candidates = [
        event
        for event in events
        if event.get("kind") == "commented"
        and event.get("actor_kind") == "bot"
        and not event.get("ask")
        and (event.get("text") or "").strip()
    ]
    status = str(item.get("status") or "").lower()

    for event in reversed(candidates):
        if _explicit_delivery_report(event.get("text") or ""):
            return {
                "source": "comment",
                "event_id": event.get("id") or "",
                "author_label": clip_bytes(event.get("actor_label") or "Bot", 128),
                "at": event.get("at"),
                "body": _clip(event.get("text")),
                "images": event.get("images") or [],
            }

    if status == "done":
        for event in reversed(candidates):
            if len(event.get("text") or "") >= 120 or event.get("images"):
                return {
                    "source": "comment",
                    "event_id": event.get("id") or "",
                    "author_label": clip_bytes(event.get("actor_label") or "Bot", 128),
                    "at": event.get("at"),
                    "body": _clip(event.get("text")),
                    "images": event.get("images") or [],
                }
        close_note = text_of(item.get("closeNote") or item.get("close_note"))
        if close_note:
            return {
                "source": "close_note",
                "event_id": "",
                "author_label": "Owner",
                "at": ms_to_rfc3339(item.get("closedAt") or item.get("closed_at")),
                "body": _clip(close_note),
                "images": [],
            }
        dispatches = [link for link in item.get("links") or [] if isinstance(link, Mapping) and str(link.get("kind") or "") == "dispatch"]
        dispatches.sort(key=lambda link: str(link.get("settledAt") or link.get("settled_at") or ""), reverse=True)
        for link in dispatches:
            subject, body = _normalize_report(link)
            if body:
                return {
                    "source": "dispatch_report",
                    "event_id": "",
                    "author_label": clip_bytes(text_of(link.get("agent")) or subject or "Worker", 128),
                    "at": ms_to_rfc3339(link.get("settledAt") or link.get("settled_at")),
                    "body": _clip(body),
                    "images": [],
                }
    return None


def normalize_events(
    raw_events: Any,
    *,
    bot_name: str,
    owner_name: str,
    max_width: int,
    quality: int,
    compress_enabled: bool,
    max_bytes: int,
    media_cache: Optional[Dict[str, Any]],
    artifact_dir: Optional[Path],
    local_media: Dict[str, Dict[str, Any]],
    media_enabled: bool = True,
) -> List[Dict[str, Any]]:
    events: List[Dict[str, Any]] = []
    if not isinstance(raw_events, list):
        return events
    for index, raw in enumerate(raw_events[:DETAIL_MAX_EVENTS]):
        if not isinstance(raw, Mapping):
            continue
        data = raw.get("data") if isinstance(raw.get("data"), Mapping) else {}
        actor_kind, actor_label = normalize_actor(raw.get("actor"), bot_name, owner_name)
        kind = clip_bytes(raw.get("kind") or "unknown", 32)
        event: Dict[str, Any] = {
            "id": clip_bytes(str(raw.get("id") or f"e{index + 1}"), 64),
            "kind": kind,
            "actor_kind": actor_kind,
            "actor_label": actor_label,
            "at": ms_to_rfc3339(raw.get("at")),
        }
        if kind == "commented":
            event["text"] = _clip(text_of(data.get("text")))
            images = data.get("images")
            refs: List[Dict[str, Any]] = []
            if media_enabled and isinstance(images, list):
                for position, image in enumerate(images[:100]):
                    if not isinstance(image, Mapping):
                        continue
                    ref, local = prepare_local_image(
                        image.get("path"),
                        max_width=max_width,
                        quality=quality,
                        compress_enabled=compress_enabled,
                        max_bytes=max_bytes,
                        media_cache=media_cache,
                        artifact_dir=artifact_dir,
                        declared_bytes=_int_or(image.get("bytes")),
                        fallback_name=str(image.get("name") or f"attachment-{position + 1}"),
                    )
                    if local and ref.get("sha256"):
                        local_media[ref["sha256"]] = local
                    refs.append(ref)
            if refs:
                event["images"] = refs
            ask = normalize_ask(data.get("ask"))
            if ask:
                event["ask"] = ask
            answers = data.get("answers")
            if isinstance(answers, str) and answers.strip():
                event["answers_id"] = clip_bytes(answers.strip(), 64)
            skipped = data.get("skipped")
            if isinstance(skipped, list):
                event["skipped"] = [(_clip(text_of(value), 500) or "") for value in skipped[:20] if text_of(value)]
        elif kind == "status":
            event["status_from"] = clip_bytes(data.get("from"), 32)
            event["status_to"] = clip_bytes(data.get("to"), 32)
            event["text"] = _clip(text_of(data.get("note")))
            event["cause"] = clip_bytes(data.get("cause"), 64)
        elif kind == "linked":
            links: List[str] = []
            raw_links = data.get("links")
            if isinstance(raw_links, list):
                links.extend(clip_bytes(item, 512) for item in raw_links if isinstance(item, (str, int)))
            automations = data.get("automations")
            if isinstance(automations, list):
                for automation in automations[:50]:
                    if isinstance(automation, Mapping) and automation.get("name"):
                        links.append(clip_bytes("automation:" + str(automation.get("name")), 512))
            if links:
                event["links"] = links[:200]
        elif kind == "made":
            event["text"] = _clip(text_of(data.get("description")))
            event["status_to"] = clip_bytes(data.get("status"), 32)
        elif kind == "wait_ended":
            event["text"] = _clip(text_of(data.get("name")) or "Wait ended")
        else:
            event["text"] = _clip(text_of(data) or f"{kind} event")
        events.append(event)
    return events


def normalize_item_detail(
    raw_item: Mapping[str, Any],
    show_result: Mapping[str, Any],
    *,
    host_id: str,
    bot_name: str = DEFAULT_BOT,
    max_width: int = DEFAULT_MEDIA_MAX_WIDTH,
    quality: int = DEFAULT_MEDIA_WEBP_QUALITY,
    compress_enabled: bool = True,
    max_bytes: int = DEFAULT_MEDIA_MAX_BYTES,
    media_cache: Optional[Dict[str, Any]] = None,
    artifact_dir: Optional[Path] = None,
    media_enabled: bool = True,
) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]]]:
    item = show_result.get("item") if isinstance(show_result.get("item"), Mapping) else raw_item
    owner = item.get("owner") if isinstance(item.get("owner"), Mapping) else {}
    owner_name = text_of(owner.get("name")) or text_of(item.get("botName")) or bot_name
    uid = str(item.get("uid") or item.get("id") or raw_item.get("uid") or "").strip()
    number = _int_or(item.get("number") if item.get("number") is not None else raw_item.get("number"))
    version = _int_or(item.get("version") if item.get("version") is not None else raw_item.get("version"))
    local_media: Dict[str, Dict[str, Any]] = {}
    events = normalize_events(
        show_result.get("events"),
        bot_name=bot_name,
        owner_name=owner_name,
        max_width=max_width,
        quality=quality,
        compress_enabled=compress_enabled,
        max_bytes=max_bytes,
        media_cache=media_cache,
        artifact_dir=artifact_dir,
        local_media=local_media,
        media_enabled=media_enabled,
    )
    media: List[Dict[str, Any]] = []
    seen_media = set()
    for event in events:
        for ref in event.get("images") or []:
            key = ref.get("sha256") or ("missing:" + str(ref.get("name")) + ":" + str(ref.get("bytes")))
            if key in seen_media:
                continue
            seen_media.add(key)
            media.append(ref)
            if len(media) >= DETAIL_MAX_MEDIA:
                break
        if len(media) >= DETAIL_MAX_MEDIA:
            break
    detail = {
        "schema_version": DETAIL_SCHEMA_VERSION,
        "host_id": sanitize_host_id(host_id),
        "uid": clip_bytes(uid, 128),
        "number": max(1, number),
        "version": max(0, version),
        "fetched_at_utc": now_rfc3339(),
        "delivery_report": build_delivery_report(item, events),
        "references": build_references(item, events),
        "media": media[:DETAIL_MAX_MEDIA],
        "events": events,
    }
    return detail, local_media


# ---------------------------------------------------------------- incremental sync


def item_identity(raw: Mapping[str, Any]) -> Tuple[str, int, int]:
    uid = str(raw.get("uid") or raw.get("id") or "").strip()
    number = _int_or(raw.get("number"))
    version = _int_or(raw.get("version"))
    return uid, number, version


def stale_detail_numbers(
    raw_items: Sequence[Mapping[str, Any]],
    cache: Mapping[str, Any],
    max_fetches: int = 15,
) -> List[int]:
    cached_items = cache.get("items") if isinstance(cache.get("items"), Mapping) else {}
    stale: List[Tuple[int, int]] = []
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            continue
        uid, number, version = item_identity(raw)
        if number < 1:
            continue
        cached = cached_items.get(str(number))
        if isinstance(cached, Mapping) and cached.get("uid") == uid and _int_or(cached.get("version")) == version:
            continue
        activity = raw.get("lastActivityAt") or raw.get("last_activity_at") or raw.get("updatedAt") or 0
        stale.append((_int_or(activity), number))
    stale.sort(reverse=True)
    numbers = [number for _activity, number in stale]
    if max_fetches > 0:
        numbers = numbers[:max_fetches]
    return numbers


def sync_stale_details(
    runner: Callable[[Sequence[str]], Any],
    raw_items: Sequence[Mapping[str, Any]],
    cache: Mapping[str, Any],
    max_fetches: int = 15,
    workers: int = 4,
    warn: Callable[[str], None] = lambda _msg: None,
) -> Tuple[List[int], Dict[int, Dict[str, Any]]]:
    numbers = stale_detail_numbers(raw_items, cache, max_fetches)
    return numbers, fetch_item_details(runner, numbers, workers=workers, warn=warn)


def pending_detail_numbers(cache: Mapping[str, Any], server_versions: Mapping[str, Any]) -> List[str]:
    cached_items = cache.get("items") if isinstance(cache.get("items"), Mapping) else {}
    pending: List[str] = []
    for number, entry in cached_items.items():
        if not isinstance(entry, Mapping) or not isinstance(entry.get("detail"), Mapping):
            continue
        version = _int_or(entry.get("version"), -1)
        if _int_or(server_versions.get(str(number)), -1) == version:
            continue
        pending.append(str(number))
    return pending


def fetch_item_details(
    runner: Callable[[Sequence[str]], Any],
    numbers: Sequence[int],
    workers: int = 4,
    warn: Callable[[str], None] = lambda _msg: None,
) -> Dict[int, Dict[str, Any]]:
    results: Dict[int, Dict[str, Any]] = {}
    if not numbers:
        return results
    bounded = max(1, min(8, int(workers or 1)))

    def fetch(number: int) -> Tuple[int, Optional[Dict[str, Any]], Optional[str]]:
        try:
            payload = parse_result(runner(["bot", "item", "show", str(number)]))
            return number, payload, None
        except Exception as exc:  # noqa: BLE001 - individual item failures never abort the tick
            return number, None, str(exc)

    with ThreadPoolExecutor(max_workers=bounded) as pool:
        for number, payload, error in pool.map(fetch, numbers):
            if error:
                warn(f"item show {number} failed: {error}")
                continue
            if payload is not None:
                results[number] = dict(payload)
    return results


def apply_detail_hints(payload: Dict[str, Any], cache: Mapping[str, Any]) -> None:
    items = payload.get("items")
    if not isinstance(items, list):
        return
    cached_items = cache.get("items") if isinstance(cache.get("items"), Mapping) else {}
    for item in items:
        if not isinstance(item, dict):
            continue
        number = _int_or(item.get("number"))
        entry = cached_items.get(str(number))
        detail = entry.get("detail") if isinstance(entry, Mapping) and isinstance(entry.get("detail"), Mapping) else None
        if not detail:
            continue
        events = detail.get("events") if isinstance(detail.get("events"), list) else []
        item["comment_count"] = sum(1 for event in events if isinstance(event, Mapping) and event.get("kind") == "commented")
        media = detail.get("media") if isinstance(detail.get("media"), list) else []
        item["image_count"] = sum(1 for ref in media if isinstance(ref, Mapping) and ref.get("available"))
        item["has_delivery_report"] = bool(detail.get("delivery_report"))


def prune_cache(cache: Dict[str, Any], raw_items: Sequence[Mapping[str, Any]], cache_path: Path) -> None:
    live = {str(item_identity(raw)[1]) for raw in raw_items if isinstance(raw, Mapping) and item_identity(raw)[1] >= 1}
    items = cache.get("items") if isinstance(cache.get("items"), Mapping) else {}
    cache["items"] = {number: entry for number, entry in items.items() if number in live}
    referenced_artifacts = set()
    for entry in cache["items"].values():
        if not isinstance(entry, Mapping):
            continue
        local_media = entry.get("local_media")
        if not isinstance(local_media, Mapping):
            continue
        for local in local_media.values():
            if isinstance(local, Mapping) and local.get("upload_path"):
                referenced_artifacts.add(str(local["upload_path"]))
    artifact_dir = _media_artifact_dir(cache_path)
    if artifact_dir.is_dir():
        for artifact in artifact_dir.iterdir():
            if not MEDIA_ARTIFACT_RE.match(artifact.name) or not artifact.is_file():
                continue
            if str(artifact) in referenced_artifacts:
                continue
            try:
                artifact.unlink()
            except OSError:
                pass


def collect_media_refs(detail: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    refs: List[Mapping[str, Any]] = []
    media = detail.get("media")
    if isinstance(media, list):
        refs.extend(ref for ref in media if isinstance(ref, Mapping))
    delivery = detail.get("delivery_report")
    if isinstance(delivery, Mapping) and isinstance(delivery.get("images"), list):
        refs.extend(ref for ref in delivery["images"] if isinstance(ref, Mapping))
    events = detail.get("events")
    if isinstance(events, list):
        for event in events:
            if isinstance(event, Mapping) and isinstance(event.get("images"), list):
                refs.extend(ref for ref in event["images"] if isinstance(ref, Mapping))
    return refs


def referenced_media_hashes(details: Iterable[Mapping[str, Any]]) -> List[str]:
    seen = set()
    out: List[str] = []
    for detail in details:
        for ref in collect_media_refs(detail):
            sha = ref.get("sha256")
            if ref.get("available") and isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha) and sha not in seen:
                seen.add(sha)
                out.append(sha)
    return out


def _http_result(func: Callable[..., Tuple[int, str]], *args: Any, **kwargs: Any) -> Tuple[Optional[int], str]:
    try:
        return func(*args, **kwargs)
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        return exc.code, body
    except (OSError, ValueError) as exc:
        return None, str(exc)


def check_missing_media(
    base_url: str,
    hashes: Sequence[str],
    token: str,
    timeout: float,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> List[str]:
    if not hashes:
        return []
    status, body = post_json(
        base_url.rstrip("/") + "/api/ingest/media/check",
        {"hashes": list(hashes)[:500]},
        token,
        timeout=timeout,
        opener=opener,
    )
    if status < 200 or status >= 300:
        raise ConfigError(f"media check failed: HTTP {status}: {body[:300]}")
    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"media check returned invalid JSON: {exc}") from exc
    missing = payload.get("missing") if isinstance(payload, Mapping) else None
    if not isinstance(missing, list):
        return []
    return [str(sha) for sha in missing if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{64}", sha)]


def upload_media(
    base_url: str,
    sha: str,
    local: Mapping[str, Any],
    token: str,
    timeout: float,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Tuple[Optional[int], str]:
    upload_path = Path(str(local.get("upload_path") or local.get("path") or ""))
    if not upload_path.is_file():
        return None, "local media file missing"
    try:
        data = upload_path.read_bytes()
    except OSError as exc:
        return None, str(exc)
    if sha256_bytes(data) != sha:
        return None, "local media digest changed"
    mime = str(local.get("mime") or "application/octet-stream")
    name = sanitize_media_name(str(local.get("name") or "attachment"))
    status, body = _http_result(
        put_bytes,
        base_url.rstrip("/") + "/api/ingest/media/" + sha,
        data,
        token,
        mime,
        name,
        timeout,
        opener,
    )
    return status, body


def push_pending_details(
    base_url: str,
    host_id: str,
    token: str,
    cache: Mapping[str, Any],
    numbers: Sequence[str],
    timeout: float,
    warn: Callable[[str], None] = lambda _msg: None,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> int:
    pushed = 0
    cached_items = cache.get("items") if isinstance(cache.get("items"), Mapping) else {}
    for number in numbers:
        entry = cached_items.get(str(number))
        detail = entry.get("detail") if isinstance(entry, Mapping) else None
        if not isinstance(detail, Mapping):
            continue
        status, body = _http_result(
            put_json,
            base_url.rstrip("/") + f"/api/ingest/hosts/{host_id}/items/{number}/detail",
            detail,
            token,
            timeout,
            opener,
        )
        if status is None or not 200 <= status < 300:
            warn(f"detail push {number} failed: HTTP {status}: {body[:300]}")
            continue
        pushed += 1
    return pushed


# ---------------------------------------------------------------- http push


def bearer_headers(token: str, content_type: str = "application/json") -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": content_type,
        "Accept": "application/json",
        "User-Agent": "fleet-sync-board/1",
    }


def _read_response(resp: Any) -> Tuple[int, str]:
    try:
        status = int(getattr(resp, "status", None) or getattr(resp, "code", 200))
        body = resp.read().decode("utf-8", errors="replace")
        return status, body
    finally:
        close = getattr(resp, "close", None)
        if callable(close):
            close()


def post_json(
    url: str,
    payload: Mapping[str, Any],
    token: str,
    timeout: float = 15.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Tuple[int, str]:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST", headers=bearer_headers(token))
    resp = opener(request, timeout=timeout)
    return _read_response(resp)


def post_text(
    url: str,
    body: str,
    timeout: float = 15.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Tuple[int, str]:
    request = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        method="POST",
        headers={"Content-Type": "text/plain; charset=utf-8", "User-Agent": "fleet-sync-board/1"},
    )
    resp = opener(request, timeout=timeout)
    return _read_response(resp)


def put_json(
    url: str,
    payload: Mapping[str, Any],
    token: str,
    timeout: float = 15.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Tuple[int, str]:
    data = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="PUT", headers=bearer_headers(token))
    resp = opener(request, timeout=timeout)
    return _read_response(resp)


def put_bytes(
    url: str,
    data: bytes,
    token: str,
    content_type: str,
    name: str,
    timeout: float = 15.0,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Tuple[int, str]:
    headers = bearer_headers(token, content_type)
    headers["X-Media-Name"] = sanitize_media_name(name)
    request = urllib.request.Request(url, data=data, method="PUT", headers=headers)
    resp = opener(request, timeout=timeout)
    return _read_response(resp)


def _prom_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def board_prometheus_lines(payload: Mapping[str, Any], media: Optional[Mapping[str, Any]] = None) -> str:
    timestamp = payload.get("synced_at_utc") or now_rfc3339()
    try:
        ts_ms = int(datetime.strptime(str(timestamp), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp() * 1000)
    except ValueError:
        ts_ms = int(datetime.now(tz=timezone.utc).timestamp() * 1000)
    host = _prom_label(payload.get("host_id", "unknown"))
    lines: List[str] = []
    counts = payload.get("counts") or {}
    for status in STATUSES:
        lines.append(
            f'fleet_board_items_count{{host_id="{host}",status="{status}"}} '
            f"{int(counts.get(status, 0))} {ts_ms}"
        )
    lines.append(f'fleet_board_active_workers{{host_id="{host}"}} {int(payload.get("active_workers_total", 0))} {ts_ms}')
    if isinstance(media, Mapping):
        if media.get("bytes") is not None:
            lines.append(f'fleet_board_media_bytes{{host_id="{host}"}} {int(media.get("bytes") or 0)} {ts_ms}')
        if media.get("count") is not None:
            lines.append(f'fleet_board_media_count{{host_id="{host}"}} {int(media.get("count") or 0)} {ts_ms}')
        if media.get("quota_bytes") is not None:
            lines.append(f'fleet_board_media_quota_bytes{{host_id="{host}"}} {int(media.get("quota_bytes") or 0)} {ts_ms}')
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- config / CLI


def load_board_policy(path: Optional[Path] = None) -> Dict[str, Any]:
    policy_path = path or (REPO_ROOT / "policy" / "compute.yaml")
    data = load_yaml(policy_path)
    board = data.get("board")
    return dict(board) if isinstance(board, Mapping) else {}


def load_vm_url(path: Optional[Path] = None) -> str:
    policy_path = path or (REPO_ROOT / "policy" / "compute.yaml")
    data = load_yaml(policy_path)
    telemetry = data.get("telemetry")
    if isinstance(telemetry, Mapping):
        return str(telemetry.get("vm_url") or "").strip()
    return ""


def resolve_url(args_url: Optional[str], env: Mapping[str, str], policy: Mapping[str, Any]) -> str:
    return str(args_url or env.get("FLEET_BOARD_URL") or policy.get("url") or "").strip()


def resolve_host_id(
    args_host_id: Optional[str],
    env: Mapping[str, str],
    policy: Mapping[str, Any],
    hostname: Optional[str] = None,
) -> str:
    raw = (
        args_host_id
        or env.get("FLEET_HOST_ID")
        or policy.get("host_id")
        or (hostname or socket.gethostname()).split(".")[0]
    )
    return sanitize_host_id(raw)


def resolve_host_label(
    args_label: Optional[str],
    policy: Mapping[str, Any],
    host_id: str,
) -> str:
    return str(args_label or policy.get("host_label") or host_id)[:64]


def resolve_bot(args_bot: Optional[str], policy: Mapping[str, Any]) -> str:
    return str(args_bot or policy.get("bot_name") or DEFAULT_BOT)


def build_endpoint(base_url: str, host_id: str) -> str:
    return base_url.rstrip("/") + f"/api/ingest/hosts/{host_id}/items"


def vm_import_endpoint(vm_url: str) -> str:
    base = vm_url.rstrip("/")
    if base.endswith("/api/v1/import/prometheus"):
        return base
    return base + "/api/v1/import/prometheus"


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Publish this host's Orca Items to the fleet board.")
    parser.add_argument("--url", help="Board base URL (default: FLEET_BOARD_URL or policy board.url)")
    parser.add_argument("--host-id", help="Host key (default: FLEET_HOST_ID, policy, hostname)")
    parser.add_argument("--host-label", help="Display label (default: policy board.host_label or host id)")
    parser.add_argument("--bot", help=f"Exact Orca bot display name (default: {DEFAULT_BOT})")
    parser.add_argument("--interval-seconds", type=int, default=180, help="Sync interval hint for the UI")
    parser.add_argument("--dry-run", action="store_true", help="Print the endpoint and payload; no network I/O")
    parser.add_argument("--include-events", action="store_true", help="Include up to 5 recent comments when present")
    parser.add_argument("--push-vm", action="store_true", help="Also push board gauges to telemetry.vm_url")
    parser.add_argument("--quiet-ok", action="store_true", help="Print nothing on success")
    parser.add_argument("--timeout", type=float, default=15.0, help="HTTP and Orca CLI timeout in seconds")
    parser.add_argument("--orca-cmd", help="Path to the orca executable (default: ORCA_CLI_COMMAND or orca)")
    parser.add_argument("--no-details", action="store_true", help="Skip item detail/event synchronization and pushes")
    parser.add_argument("--no-media", action="store_true", help="Skip local screenshot hashing and uploads")
    parser.add_argument("--cache-file", help="Override the incremental detail cache path")
    parser.add_argument("--max-detail-fetches", type=int, default=15, help="Max item show calls per run (0 = unlimited)")
    parser.add_argument("--detail-workers", type=int, default=4, help="Bounded item show worker count (1..8)")
    parser.add_argument("--max-media-bytes", type=int, default=DEFAULT_MEDIA_MAX_BYTES, help="Per-screenshot upload limit")
    parser.add_argument("--media-max-width", type=int, default=DEFAULT_MEDIA_MAX_WIDTH, help="Downscale screenshots wider than this")
    parser.add_argument("--media-webp-quality", type=int, default=DEFAULT_MEDIA_WEBP_QUALITY, help="WebP quality for optimized screenshots")
    parser.add_argument("--no-media-compress", action="store_true", help="Upload original screenshot bytes without WebP optimization")
    return parser.parse_args(argv)


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def _filter_excluded(raw_items: Sequence[Mapping[str, Any]], pattern: Optional[str]) -> List[Mapping[str, Any]]:
    if not pattern:
        return list(raw_items)
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise ConfigError(f"invalid exclude_title_regex: {exc}") from exc
    return [raw for raw in raw_items if not compiled.search(str(raw.get("title") or ""))]


def _media_count(cache: Mapping[str, Any]) -> int:
    total = 0
    items = cache.get("items") if isinstance(cache.get("items"), Mapping) else {}
    for entry in items.values():
        detail = entry.get("detail") if isinstance(entry, Mapping) else None
        media = detail.get("media") if isinstance(detail, Mapping) else None
        if isinstance(media, list):
            total += len(media)
    return total


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = parse_args(argv)
    try:
        policy = load_board_policy()
        url = resolve_url(args.url, os.environ, policy)
        host_id = resolve_host_id(args.host_id, os.environ, policy)
        host_label = resolve_host_label(args.host_label, policy, host_id)
        bot = resolve_bot(args.bot, policy)
        endpoint = build_endpoint(url or "http://board.invalid", host_id)

        runner = make_runner(args.orca_cmd, args.timeout)
        raw_items = fetch_item_pages(runner, bot)
        workers, probe_ok = fetch_workers(runner)

        exclude_pattern = policy.get("exclude_title_regex")
        active_items = _filter_excluded(raw_items, exclude_pattern)
        cache_path = resolve_cache_path(args.cache_file, os.environ, host_id)
        cache = load_cache(cache_path, host_id, _warn)

        max_width = max(1, int(args.media_max_width))
        quality = max(1, min(100, int(args.media_webp_quality)))
        max_media_bytes = max(1, int(args.max_media_bytes))
        compress_enabled = not args.no_media_compress

        stale_numbers = [] if args.no_details else stale_detail_numbers(active_items, cache, args.max_detail_fetches)

        if args.dry_run:
            payload = build_payload(
                raw_items,
                workers,
                host_id=host_id,
                host_label=host_label,
                bot_name=bot,
                sync_interval_seconds=args.interval_seconds,
                worker_probe_ok=probe_ok,
                project_rules=policy.get("project_rules"),
                exclude_title_regex=exclude_pattern,
                include_events=args.include_events,
            )
            apply_detail_hints(payload, cache)
            print(
                json.dumps(
                    {
                        "endpoint": endpoint if url else None,
                        "payload": payload,
                        "stale_detail_numbers": stale_numbers,
                        "media_count": _media_count(cache),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 0

        if not args.no_details and stale_numbers:
            by_number = {str(item_identity(raw)[1]): raw for raw in active_items}
            fetched = fetch_item_details(runner, stale_numbers, workers=args.detail_workers, warn=_warn)
            for number, show_result in fetched.items():
                raw = by_number.get(str(number))
                if raw is None:
                    continue
                detail, local_media = normalize_item_detail(
                    raw,
                    show_result,
                    host_id=host_id,
                    bot_name=bot,
                    max_width=max_width,
                    quality=quality,
                    compress_enabled=compress_enabled,
                    max_bytes=max_media_bytes,
                    media_cache=cache.get("media_cache"),
                    artifact_dir=_media_artifact_dir(cache_path),
                    media_enabled=not args.no_media,
                )
                uid, _number, version = item_identity(raw)
                cache["items"][str(number)] = {
                    "uid": uid,
                    "version": version,
                    "fetched_at_utc": detail["fetched_at_utc"],
                    "detail": detail,
                    "local_media": local_media,
                }
            prune_cache(cache, active_items, cache_path)
            save_cache(cache_path, cache)

        payload = build_payload(
            raw_items,
            workers,
            host_id=host_id,
            host_label=host_label,
            bot_name=bot,
            sync_interval_seconds=args.interval_seconds,
            worker_probe_ok=probe_ok,
            project_rules=policy.get("project_rules"),
            exclude_title_regex=exclude_pattern,
            include_events=args.include_events,
        )
        apply_detail_hints(payload, cache)

        if not url:
            raise ConfigError("board URL is not configured (use --url, FLEET_BOARD_URL, or policy board.url)")
        token = os.environ.get("FLEET_INGEST_TOKEN", "")
        if not token:
            raise ConfigError("FLEET_INGEST_TOKEN is required for ingest (env only, never argv)")

        status, body = post_json(endpoint, payload, token, timeout=args.timeout)
        if status < 200 or status >= 300:
            raise ConfigError(f"board rejected payload: HTTP {status}: {body[:500]}")

        server_payload: Mapping[str, Any] = {}
        try:
            decoded = json.loads(body)
            if isinstance(decoded, Mapping):
                server_payload = decoded
        except json.JSONDecodeError:
            server_payload = {}

        detail_versions = server_payload.get("detail_versions")
        server_media = server_payload.get("media") if isinstance(server_payload.get("media"), Mapping) else None
        media_uploaded = 0

        if not args.no_details and isinstance(detail_versions, Mapping):
            cached_items = cache.get("items") if isinstance(cache.get("items"), Mapping) else {}
            pending = pending_detail_numbers(cache, detail_versions)
            pending_details: List[Mapping[str, Any]] = [
                cached_items[number]["detail"]
                for number in pending
                if isinstance(cached_items.get(number), Mapping) and isinstance(cached_items[number].get("detail"), Mapping)
            ]

            if pending and not args.no_media:
                hashes = referenced_media_hashes(pending_details)
                if hashes:
                    try:
                        missing = check_missing_media(url, hashes, token, args.timeout)
                    except (ConfigError, OSError, ValueError) as exc:
                        _warn(f"media check failed: {exc}")
                        missing = []
                    local_by_sha: Dict[str, Mapping[str, Any]] = {}
                    for entry in cached_items.values():
                        if not isinstance(entry, Mapping):
                            continue
                        local_media = entry.get("local_media")
                        if isinstance(local_media, Mapping):
                            for sha, local in local_media.items():
                                if isinstance(local, Mapping):
                                    local_by_sha[str(sha)] = local
                    for sha in missing:
                        local = local_by_sha.get(sha)
                        if not local:
                            _warn(f"missing local media for {sha}")
                            continue
                        media_status, media_body = upload_media(url, sha, local, token, args.timeout)
                        if media_status is None or not 200 <= media_status < 300:
                            _warn(f"media upload {sha[:12]} failed: HTTP {media_status}: {media_body[:300]}")
                            continue
                        media_uploaded += 1

            if pending:
                pushed = push_pending_details(url, host_id, token, cache, pending, args.timeout, _warn)
                if pushed < len(pending):
                    _warn(f"pushed {pushed}/{len(pending)} item details")

        vm_status = ""
        if args.push_vm:
            vm_url = load_vm_url()
            if vm_url:
                vm_status, vm_body = post_text(
                    vm_import_endpoint(vm_url),
                    board_prometheus_lines(payload, server_media),
                    timeout=args.timeout,
                )
                if vm_status < 200 or vm_status >= 300:
                    raise ConfigError(f"telemetry rejected metrics: HTTP {vm_status}: {vm_body[:500]}")
            elif not args.quiet_ok:
                print("note: --push-vm requested but telemetry.vm_url is empty", file=sys.stderr)

        if not args.quiet_ok:
            print(
                f"synced host={host_id} items={len(payload['items'])} "
                f"active_workers={payload['active_workers_total']} status={status}"
                f" details={len(pending) if not args.no_details and isinstance(detail_versions, Mapping) else 0}"
                f" media_uploaded={media_uploaded}"
                + (f" vm_status={vm_status}" if vm_status else "")
            )
        return 0
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
