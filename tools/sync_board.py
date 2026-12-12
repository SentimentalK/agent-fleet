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
import json
import os
import re
import socket
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

from probe import load_yaml  # noqa: E402

STATUSES = ("needs_you", "in_progress", "waiting", "planned", "done", "canceled")
DEFAULT_BOT = "Chief Of Staff"
HOST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
PR_REF_RE = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)#(?P<number>\d+)$")
PR_URL_RE = re.compile(r"^https?://github\.com/([^/]+)/([^/]+)/pull/(\d+)")
TAG_RE = re.compile(r"^\s*\[([A-Za-z0-9][A-Za-z0-9._-]{0,63})\]")
GITHUB_PR_URL = "https://github.com/{owner}/{repo}/pull/{number}"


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
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or any(ch.isspace() or ord(ch) < 0x20 for ch in raw):
        return None
    try:
        parsed = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    return raw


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
        "kind": kind or "link",
        "ref": ref,
        "title": text_of(raw.get("title")) or ref,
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

    cleaned = sorted({p.strip().lower() for p in projects if p and p.strip()})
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
                        "author": text_of(comment.get("author")) or text_of(comment.get("actor")) or "unknown",
                        "body": body,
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
        "uid": uid,
        "number": max(0, number),
        "title": title,
        "description": text_of(raw.get("description")) or "",
        "done_means": text_of(raw.get("doneMeans") or raw.get("done_means")) or "",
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


def _prom_label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def board_prometheus_lines(payload: Mapping[str, Any]) -> str:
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
    return parser.parse_args(argv)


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

        payload = build_payload(
            raw_items,
            workers,
            host_id=host_id,
            host_label=host_label,
            bot_name=bot,
            sync_interval_seconds=args.interval_seconds,
            worker_probe_ok=probe_ok,
            project_rules=policy.get("project_rules"),
            exclude_title_regex=policy.get("exclude_title_regex"),
            include_events=args.include_events,
        )

        if args.dry_run:
            print(json.dumps({"endpoint": endpoint if url else None, "payload": payload}, indent=2, sort_keys=True))
            return 0

        if not url:
            raise ConfigError("board URL is not configured (use --url, FLEET_BOARD_URL, or policy board.url)")
        token = os.environ.get("FLEET_INGEST_TOKEN", "")
        if not token:
            raise ConfigError("FLEET_INGEST_TOKEN is required for ingest (env only, never argv)")

        status, body = post_json(endpoint, payload, token, timeout=args.timeout)
        if status < 200 or status >= 300:
            raise ConfigError(f"board rejected payload: HTTP {status}: {body[:500]}")

        vm_status = ""
        if args.push_vm:
            vm_url = load_vm_url()
            if vm_url:
                vm_status, vm_body = post_text(
                    vm_import_endpoint(vm_url),
                    board_prometheus_lines(payload),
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
