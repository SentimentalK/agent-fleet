"""Unit tests for tools/sync_board.py."""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import sync_board  # noqa: E402


def raw_item(**overrides):
    item = {
        "uid": "uid-1",
        "number": 10,
        "title": "[agent-fleet] Do the thing",
        "description": "A detailed description",
        "doneMeans": "Tests pass",
        "status": "in_progress",
        "question": None,
        "wait": None,
        "closeNote": None,
        "links": [],
        "version": 3,
        "createdAt": 1735689600000,
        "updatedAt": 1735689600000,
        "lastActivityAt": 1735689600000,
        "closedAt": None,
    }
    item.update(overrides)
    return item


def dispatch_link(ref="ctx_1", **overrides):
    link = {
        "kind": "dispatch",
        "ref": ref,
        "title": "Worker title",
        "startedAt": 1735689600000,
        "settledAt": None,
        "report": None,
    }
    link.update(overrides)
    return link


class TimestampTests(unittest.TestCase):
    def test_ms_to_rfc3339(self) -> None:
        self.assertEqual(sync_board.ms_to_rfc3339(1735689600000), "2025-01-01T00:00:00Z")
        self.assertEqual(sync_board.ms_to_rfc3339("1735689600000"), "2025-01-01T00:00:00Z")

    def test_invalid_timestamps_become_none(self) -> None:
        for value in (None, "", "not-a-number", True, {}, []):
            self.assertIsNone(sync_board.ms_to_rfc3339(value), value)


class UrlTests(unittest.TestCase):
    def test_http_urls_allowed(self) -> None:
        self.assertEqual(sync_board.sanitize_url("https://example.com/docs"), "https://example.com/docs")
        self.assertEqual(sync_board.sanitize_url("http://example.com"), "http://example.com")

    def test_non_http_urls_rejected(self) -> None:
        for value in (
            "javascript:alert(1)",
            "data:text/html,<script>alert(1)</script>",
            "file:///etc/passwd",
            "ftp://example.com/x",
            "https://",
            "https://example.com/a b",
            "https://example.com\\n",
            "https://example.com\\",
            "https://exa\\mple.com",
        ):
            self.assertIsNone(sync_board.sanitize_url(value), value)

    def test_bare_url_stops_at_literal_backslash_n(self) -> None:
        snippet = 'print("URL: https://example.com\\n")'
        self.assertEqual(sync_board.extract_urls(snippet), ["https://example.com"])
        item = raw_item(description=snippet)
        self.assertEqual(
            [ref["url"] for ref in sync_board.build_references(item, [])],
            ["https://example.com"],
        )

    def test_extract_urls_trims_brackets_and_parens(self) -> None:
        self.assertEqual(
            sync_board.extract_urls("see (https://example.com/a) and [https://example.com/b]"),
            ["https://example.com/a", "https://example.com/b"],
        )


class HostIdTests(unittest.TestCase):
    def test_sanitizes_to_schema(self) -> None:
        self.assertEqual(sync_board.sanitize_host_id("Workstation A.example.com"), "workstation-a-example-com")
        self.assertEqual(sync_board.sanitize_host_id("server_01"), "server_01")
        self.assertTrue(sync_board.HOST_ID_RE.match(sync_board.sanitize_host_id("..")))

    def test_empty_falls_back(self) -> None:
        self.assertEqual(sync_board.sanitize_host_id(""), "host")
        self.assertEqual(sync_board.sanitize_host_id(None), "host")


class PaginationTests(unittest.TestCase):
    def test_follows_next_cursor_and_uses_max_page_size(self) -> None:
        calls = []
        pages = {
            None: {"ok": True, "result": {"items": [{"uid": "1"}], "nextCursor": "c1"}},
            "c1": {"ok": True, "result": {"items": [{"uid": "2"}], "nextCursor": None}},
        }

        def runner(args):
            calls.append(list(args))
            cursor = args[args.index("--cursor") + 1] if "--cursor" in args else None
            return pages[cursor]

        items = sync_board.fetch_item_pages(runner, "Chief Of Staff")
        self.assertEqual([item["uid"] for item in items], ["1", "2"])
        self.assertIn("--all", calls[0])
        self.assertIn("100", calls[0])
        self.assertIn("--cursor", calls[1])
        self.assertIn("c1", calls[1])

    def test_repeated_cursor_does_not_loop(self) -> None:
        def runner(args):
            return {"result": {"items": [{"uid": "x"}], "nextCursor": "same"}}

        items = sync_board.fetch_item_pages(runner, "bot")
        self.assertEqual(len(items), 2)


class WorkerJoinTests(unittest.TestCase):
    def test_live_worker_marks_only_live_dispatches(self) -> None:
        workers = [
            {"dispatchId": "ctx_live", "agent": "agent/live", "host": "node", "liveness": "live", "state": "working"},
            {"dispatchId": "ctx_exited", "agent": "agent/exited", "host": "node", "liveness": "exited", "state": "done"},
        ]
        raw = raw_item(
            links=[
                dispatch_link("ctx_live"),
                dispatch_link("ctx_exited", report={"subject": "Old report", "body": "Report body"}),
            ]
        )
        payload = sync_board.build_payload([raw], workers, host_id="workstation-a")
        item = payload["items"][0]
        activity = item["live_activity"]
        self.assertTrue(activity["is_working"])
        self.assertEqual(activity["active_count"], 1)
        self.assertEqual(activity["active_workers"][0]["dispatch_id"], "ctx_live")
        self.assertEqual(activity["active_workers"][0]["agent"], "agent/live")
        self.assertEqual(payload["active_workers_total"], 1)
        self.assertTrue(item["links"][0]["is_live"])
        self.assertFalse(item["links"][1]["is_live"])
        self.assertEqual(item["links"][1]["report_subject"], "Old report")
        self.assertEqual(item["links"][1]["report_body"], "Report body")

    def test_summary_priority_prefers_question_then_wait_then_report_then_live_title(self) -> None:
        workers = [{"dispatchId": "ctx_live", "liveness": "live", "agent": "a", "host": "h"}]
        cases = [
            ({"question": {"text": "Pick one"}, "wait": "later"}, "Pick one"),
            ({"wait": {"note": "DNS"}}, "DNS"),
            (
                {
                    "links": [
                        dispatch_link("ctx_live", title="Live title"),
                        dispatch_link("ctx_old", report={"subject": "Report subject"}, startedAt=1735689700000),
                    ]
                },
                "Report subject",
            ),
            ({"links": [dispatch_link("ctx_live", title="Live title")]}, "Live title"),
            ({"closeNote": "Closed note"}, "Closed note"),
        ]
        for overrides, expected in cases:
            with self.subTest(expected=expected):
                payload = sync_board.build_payload([raw_item(**overrides)], workers, host_id="workstation-a")
                self.assertEqual(payload["items"][0]["live_activity"]["latest_summary"], expected)

    def test_worker_probe_failure_still_builds_payload(self) -> None:
        def failing_runner(args):
            raise sync_board.ConfigError("no workers")

        workers, ok = sync_board.fetch_workers(failing_runner)
        self.assertEqual(workers, [])
        self.assertFalse(ok)
        payload = sync_board.build_payload([raw_item()], workers, host_id="workstation-a", worker_probe_ok=ok)
        self.assertFalse(payload["worker_probe_ok"])
        self.assertFalse(payload["items"][0]["live_activity"]["is_working"])


class ProjectInferenceTests(unittest.TestCase):
    def test_tag_rules_pr_repo_and_fallback(self) -> None:
        rules = {"agent-fleet": ["fleet board"]}
        item = raw_item(title="[homelab] fleet board work", links=[{"kind": "pr", "ref": "owner/repo#42"}])
        projects = sync_board.infer_projects(item, rules)
        self.assertEqual(projects, ["agent-fleet", "homelab", "repo"])

    def test_duplicate_projects_are_removed(self) -> None:
        item = raw_item(title="[Agent-Fleet] agent-fleet", links=[{"kind": "pr", "ref": "owner/agent-fleet#1"}])
        self.assertEqual(sync_board.infer_projects(item), ["agent-fleet"])

    def test_fallback_is_general(self) -> None:
        self.assertEqual(sync_board.infer_projects(raw_item(title="nothing matches")), ["general"])


class NormalizationTests(unittest.TestCase):
    def test_pr_ref_synthesizes_github_url(self) -> None:
        payload = sync_board.build_payload(
            [raw_item(links=[{"kind": "pr", "ref": "owner/repo#7", "title": "Fix it"}])],
            [],
            host_id="workstation-a",
        )
        link = payload["items"][0]["links"][0]
        self.assertEqual(link["url"], "https://github.com/owner/repo/pull/7")

    def test_javascript_link_url_is_dropped(self) -> None:
        payload = sync_board.build_payload(
            [raw_item(links=[{"kind": "url", "ref": "x", "title": "x", "url": "javascript:alert(1)"}])],
            [],
            host_id="workstation-a",
        )
        self.assertIsNone(payload["items"][0]["links"][0]["url"])

    def test_counts_and_timestamps(self) -> None:
        items = [
            raw_item(uid="a", status="needs_you"),
            raw_item(uid="b", status="done"),
            raw_item(uid="c", status="not-a-status"),
        ]
        payload = sync_board.build_payload(items, [], host_id="workstation-a", synced_at_utc="2026-12-12T20:15:00Z")
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["host_id"], "workstation-a")
        self.assertEqual(payload["host_label"], "workstation-a")
        self.assertEqual(payload["synced_at_utc"], "2026-12-12T20:15:00Z")
        self.assertEqual(payload["items"][2]["status"], "planned")
        self.assertEqual(payload["counts"]["needs_you"], 1)
        self.assertEqual(payload["counts"]["done"], 1)
        self.assertEqual(payload["counts"]["planned"], 1)
        self.assertEqual(payload["counts"]["total"], 3)
        self.assertEqual(payload["items"][0]["created_at"], "2025-01-01T00:00:00Z")

    def test_exclude_title_regex_filters_items(self) -> None:
        payload = sync_board.build_payload(
            [raw_item(uid="a", title="secret plan"), raw_item(uid="b", title="public plan")],
            [],
            host_id="workstation-a",
            exclude_title_regex=r"secret",
        )
        self.assertEqual([item["uid"] for item in payload["items"]], ["b"])
        self.assertEqual(payload["counts"]["total"], 1)

    def test_invalid_regex_raises(self) -> None:
        with self.assertRaises(sync_board.ConfigError):
            sync_board.build_payload([], [], host_id="workstation-a", exclude_title_regex="[")

    def test_items_without_uid_or_title_are_skipped(self) -> None:
        payload = sync_board.build_payload(
            [raw_item(uid=""), raw_item(uid="x", title=""), raw_item(uid="ok", title="Keep")],
            [],
            host_id="workstation-a",
        )
        self.assertEqual([item["uid"] for item in payload["items"]], ["ok"])

    def test_include_events_limits_comments(self) -> None:
        comments = [{"author": "a", "body": "body-%d" % i, "createdAt": 1735689600000} for i in range(8)]
        payload = sync_board.build_payload(
            [raw_item(recentComments=comments)],
            [],
            host_id="workstation-a",
            include_events=True,
        )
        self.assertEqual(len(payload["items"][0]["recent_comments"]), 5)
        default_payload = sync_board.build_payload([raw_item(recentComments=comments)], [], host_id="workstation-a")
        self.assertEqual(default_payload["items"][0]["recent_comments"], [])


class ConfigResolutionTests(unittest.TestCase):
    def test_precedence_flags_env_policy(self) -> None:
        policy = {"url": "https://policy.example.com", "host_id": "policy-host", "bot_name": "Policy Bot"}
        env = {"FLEET_BOARD_URL": "https://env.example.com", "FLEET_HOST_ID": "env-host"}
        self.assertEqual(sync_board.resolve_url("https://flag.example.com", env, policy), "https://flag.example.com")
        self.assertEqual(sync_board.resolve_url(None, env, policy), "https://env.example.com")
        self.assertEqual(sync_board.resolve_url(None, {}, policy), "https://policy.example.com")
        self.assertEqual(sync_board.resolve_host_id("Flag Host", env, policy), "flag-host")
        self.assertEqual(sync_board.resolve_host_id(None, env, policy), "env-host")
        self.assertEqual(sync_board.resolve_host_id(None, {}, policy), "policy-host")
        self.assertEqual(sync_board.resolve_bot(None, policy), "Policy Bot")
        self.assertEqual(sync_board.resolve_bot("Cli Bot", policy), "Cli Bot")
        self.assertEqual(sync_board.resolve_host_label(None, policy, "policy-host"), "policy-host")

    def test_endpoint_building(self) -> None:
        self.assertEqual(
            sync_board.build_endpoint("https://fleet.example.com/", "workstation-a"),
            "https://fleet.example.com/api/ingest/hosts/workstation-a/items",
        )
        self.assertEqual(
            sync_board.vm_import_endpoint("http://metrics.example.com:8428"),
            "http://metrics.example.com:8428/api/v1/import/prometheus",
        )
        self.assertEqual(
            sync_board.vm_import_endpoint("http://metrics.example.com:8428/api/v1/import/prometheus"),
            "http://metrics.example.com:8428/api/v1/import/prometheus",
        )


class FakeResponse:
    def __init__(self, status: int = 200, body: str = '{"ok":true}') -> None:
        self.status = status
        self._body = body.encode("utf-8")
        self.closed = False

    def read(self) -> bytes:
        return self._body

    def close(self) -> None:
        self.closed = True


class PushTests(unittest.TestCase):
    def test_post_json_sets_bearer_and_body(self) -> None:
        captured = {}

        def opener(request, timeout=0):
            captured["url"] = request.full_url
            captured["headers"] = dict(request.headers)
            captured["body"] = json.loads(request.data.decode("utf-8"))
            captured["timeout"] = timeout
            return FakeResponse(200, '{"ok":true}')

        status, body = sync_board.post_json(
            "https://fleet.example.com/api/ingest/hosts/workstation-a/items",
            {"schema_version": 1},
            "test-token",
            timeout=9,
            opener=opener,
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, '{"ok":true}')
        self.assertEqual(captured["url"], "https://fleet.example.com/api/ingest/hosts/workstation-a/items")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer test-token")
        self.assertEqual(captured["headers"]["Content-type"], "application/json")
        self.assertEqual(captured["body"], {"schema_version": 1})
        self.assertEqual(captured["timeout"], 9)

    def test_prometheus_lines_are_deterministic(self) -> None:
        payload = sync_board.build_payload(
            [raw_item(uid="a", status="needs_you"), raw_item(uid="b", status="done")],
            [{"dispatchId": "ctx", "liveness": "live"}],
            host_id="workstation-a",
            synced_at_utc="2026-12-12T20:15:00Z",
        )
        lines = sync_board.board_prometheus_lines(payload)
        self.assertIn('fleet_board_items_count{host_id="workstation-a",status="needs_you"} 1 1797106500000', lines)
        self.assertIn('fleet_board_items_count{host_id="workstation-a",status="done"} 1 1797106500000', lines)
        self.assertIn('fleet_board_active_workers{host_id="workstation-a"} 1 1797106500000', lines)
        self.assertEqual(lines, sync_board.board_prometheus_lines(payload))


if __name__ == "__main__":
    unittest.main()

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
WEBP_MAGIC = b"RIFF\x00\x00\x00\x00WEBP"


def png_bytes(size=64, seed=1):
    data = PNG_MAGIC + bytes((seed + i) % 251 for i in range(max(0, size - len(PNG_MAGIC))))
    return data


def webp_bytes(size=32, seed=2):
    return WEBP_MAGIC + bytes((seed + i) % 251 for i in range(max(0, size - len(WEBP_MAGIC))))


def detail_event(event_id="e1", kind="commented", text="", actor="bot", images=None, ask=None, answers=None):
    payload = {"text": text}
    if images:
        payload["images"] = images
    if ask:
        payload["ask"] = ask
    if answers:
        payload["answers"] = answers
    return {
        "id": event_id,
        "kind": kind,
        "actor": {"kind": actor},
        "actor_kind": actor,
        "actor_label": "Bot" if actor == "bot" else actor.capitalize(),
        "text": text,
        "images": images or [],
        "ask": ask,
        "answers_id": answers or "",
        "data": payload,
        "at": 1735689600000,
    }


def show_result(number=10, version=3, events=None, uid="uid-1", status="in_progress", **raw_overrides):
    item = raw_item(uid=uid, number=number, version=version, status=status, **raw_overrides)
    return {"item": item, "events": events or []}


def cache_item(uid="uid-1", version=3, detail=None, local_media=None):
    return {
        "uid": uid,
        "version": version,
        "fetched_at_utc": "2026-12-12T23:55:00Z",
        "detail": detail if detail is not None else {"media": [], "events": [], "delivery_report": None},
        "local_media": local_media or {},
    }


class DetailCacheTests(unittest.TestCase):
    def test_steady_state_cache_hit_runs_zero_item_show(self):
        raw = raw_item(uid="uid-1", number=10, version=3)
        cache = {"cache_version": 1, "host_id": "workstation-a", "items": {"10": cache_item()}, "media_cache": {}}
        calls = []

        def runner(args):
            calls.append(list(args))
            return {"result": {"item": raw, "events": []}}

        numbers, details = sync_board.sync_stale_details(runner, [raw], cache)
        self.assertEqual(numbers, [])
        self.assertEqual(details, {})
        self.assertEqual(calls, [])

    def test_version_increment_fetches_only_that_item(self):
        raw_a = raw_item(uid="uid-a", number=10, version=3)
        raw_b = raw_item(uid="uid-b", number=11, version=4)
        cache = {
            "cache_version": 1,
            "host_id": "workstation-a",
            "items": {"10": cache_item(uid="uid-a", version=3), "11": cache_item(uid="uid-b", version=4)},
            "media_cache": {},
        }
        raw_b["version"] = 5
        calls = []

        def runner(args):
            calls.append(list(args))
            return {"ok": True, "result": {"item": raw_b, "events": []}}

        numbers, details = sync_board.sync_stale_details(runner, [raw_a, raw_b], cache)
        self.assertEqual(numbers, [11])
        self.assertEqual(calls, [["bot", "item", "show", "11"]])
        self.assertIn(11, details)

    def test_empty_detail_versions_repushes_without_item_show(self):
        cache = {
            "cache_version": 1,
            "host_id": "workstation-a",
            "items": {"10": cache_item(version=5, detail={"media": [], "events": [], "delivery_report": None})},
            "media_cache": {},
        }
        pending = sync_board.pending_detail_numbers(cache, {})
        self.assertEqual(pending, ["10"])
        captured = []

        def opener(request, timeout=0):
            captured.append(request)
            return FakeResponse(200, '{"ok":true}')

        pushed = sync_board.push_pending_details(
            "https://fleet.example.com", "workstation-a", "token", cache, pending, 5, opener=opener
        )
        self.assertEqual(pushed, 1)
        self.assertEqual(len(captured), 1)
        self.assertEqual(captured[0].get_method(), "PUT")
        self.assertTrue(captured[0].full_url.endswith("/api/ingest/hosts/workstation-a/items/10/detail"))


class DetailNormalizationTests(unittest.TestCase):
    def test_local_paths_never_cross_the_wire(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shot.png"
            path.write_bytes(png_bytes(80))
            show = show_result(events=[detail_event(images=[{"path": str(path), "name": "shot.png", "bytes": 80}])])
            detail, local = sync_board.normalize_item_detail(show, show, host_id="workstation-a", compress_enabled=False)
            serialized = json.dumps(detail, ensure_ascii=False)
            self.assertNotIn(str(path), serialized)
            self.assertNotIn(tmp, serialized)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(detail["media"][0]["sha256"], digest)
            self.assertEqual(detail["media"][0]["mime"], "image/png")
            self.assertIn(digest, local)
            self.assertEqual(local[digest]["path"], str(path.resolve()))

    def test_missing_bad_magic_and_oversized_media_degrade(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.png"
            good.write_bytes(png_bytes(64))
            bad = Path(tmp) / "note.txt"
            bad.write_text("not an image", encoding="utf-8")
            images = [
                {"path": str(Path(tmp) / "missing.png"), "name": "missing.png", "bytes": 12},
                {"path": str(bad), "name": "note.txt", "bytes": 11},
                {"path": str(good), "name": "good.png", "bytes": 64},
            ]
            show = show_result(events=[detail_event(images=images)])
            detail, local = sync_board.normalize_item_detail(
                show, show, host_id="workstation-a", compress_enabled=False, max_bytes=10
            )
            refs = detail["media"]
            self.assertFalse(refs[0]["available"])
            self.assertFalse(refs[1]["available"])
            self.assertFalse(refs[2]["available"])
            self.assertEqual(refs[2]["note"], "exceeds max media bytes")
            self.assertEqual(local, {})

            with mock.patch.object(Path, "read_bytes", side_effect=OSError("permission denied")):
                denied, denied_local = sync_board.prepare_local_image(
                    str(good),
                    max_width=1600,
                    quality=82,
                    compress_enabled=False,
                    max_bytes=1024 * 1024,
                )
            self.assertFalse(denied["available"])
            self.assertEqual(denied["note"], "unreadable file")
            self.assertIsNone(denied_local)

    def test_image_count_hints(self):
        payload = sync_board.build_payload([raw_item(number=10)], [], host_id="workstation-a")
        detail = {
            "events": [
                {"kind": "commented", "text": "one"},
                {"kind": "commented", "text": "two"},
                {"kind": "status", "text": ""},
            ],
            "media": [{"available": True}, {"available": False}],
            "delivery_report": {"source": "comment", "body": "x"},
        }
        cache = {"items": {"10": {"detail": detail}}}
        sync_board.apply_detail_hints(payload, cache)
        item = payload["items"][0]
        self.assertEqual(item["comment_count"], 2)
        self.assertEqual(item["image_count"], 1)
        self.assertTrue(item["has_delivery_report"])


class DeliveryReportTests(unittest.TestCase):
    def test_explicit_marker_pins_in_progress(self):
        events = [detail_event("e1", text="## Delivery Report\n\nShipped"), detail_event("e2", text="progress update")]
        report = sync_board.build_delivery_report({"status": "in_progress"}, events)
        self.assertEqual(report["event_id"], "e1")
        self.assertEqual(report["source"], "comment")

    def test_five_part_markers_pin_planned_item(self):
        text = "① 原始目标\n② 交付物\n③ 客观证据\n"
        report = sync_board.build_delivery_report({"status": "planned"}, [detail_event("e7", text=text)])
        self.assertEqual(report["event_id"], "e7")

    def test_done_item_falls_back_to_rich_comment(self):
        body = "x" * 140
        report = sync_board.build_delivery_report({"status": "done"}, [detail_event("e2", text=body)])
        self.assertEqual(report["source"], "comment")
        self.assertEqual(report["event_id"], "e2")

    def test_progress_note_on_open_item_is_not_pinned(self):
        report = sync_board.build_delivery_report({"status": "in_progress"}, [detail_event("e1", text="halfway there")])
        self.assertIsNone(report)

    def test_close_note_and_dispatch_report_legacy_fallbacks(self):
        close = sync_board.build_delivery_report({"status": "done", "closeNote": "Closed by owner"}, [])
        self.assertEqual(close["source"], "close_note")
        self.assertEqual(close["body"], "Closed by owner")
        dispatch = sync_board.build_delivery_report(
            {"status": "done", "links": [{"kind": "dispatch", "report": {"body": "Worker report body"}, "settledAt": 1735689600000}]},
            [],
        )
        self.assertEqual(dispatch["source"], "dispatch_report")
        self.assertEqual(dispatch["body"], "Worker report body")


class Utf8ByteLimitTests(unittest.TestCase):
    def test_long_cjk_label_truncates_within_500_bytes(self) -> None:
        ref = sync_board.classify_reference("https://example.com/path", "标" * 400)
        self.assertLessEqual(len(ref["label"].encode("utf-8")), 500)
        self.assertTrue(ref["label"])

    def test_long_cjk_event_text_and_uid_fit_go_caps(self) -> None:
        text = "长" * 20000
        show = show_result(events=[detail_event(text=text)], uid="u" * 200)
        detail, _local = sync_board.normalize_item_detail(show, show, host_id="workstation-a")
        self.assertLessEqual(len(detail["uid"].encode("utf-8")), 128)
        self.assertLessEqual(len(detail["events"][0]["text"].encode("utf-8")), 32000)
        self.assertTrue(detail["events"][0]["text"].endswith("长"))

    def test_long_cjk_media_name_keeps_extension_within_120_bytes(self) -> None:
        name = sync_board.sanitize_media_name("截" * 200 + ".png")
        self.assertLessEqual(len(name.encode("utf-8")), 120)
        self.assertTrue(name.endswith(".png"))
        self.assertTrue(name.startswith("截"))

    def test_long_cjk_delivery_body_fits_32000_bytes(self) -> None:
        item = raw_item(status="done", title="[agent-fleet] Ship it")
        event = detail_event(kind="commented", text="## 交付汇报\n" + "证" * 20000)
        event["actor"] = {"kind": "bot"}
        event["actor_kind"] = "bot"
        event["actor_label"] = "Bot"
        show = show_result(events=[event], status="done")
        detail, _local = sync_board.normalize_item_detail(show, show, host_id="workstation-a")
        self.assertIsNotNone(detail["delivery_report"])
        self.assertLessEqual(len(detail["delivery_report"]["body"].encode("utf-8")), 32000)


class CacheVersionMigrationTests(unittest.TestCase):
    def test_stale_cache_version_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "workstation-a.json"
            path.write_text(
                json.dumps(
                    {
                        "cache_version": 1,
                        "host_id": "workstation-a",
                        "items": {"10": cache_item(detail={"references": [{"url": "https://example.com\\n"}]})},
                        "media_cache": {},
                    }
                ),
                encoding="utf-8",
            )
            warnings = []
            cache = sync_board.load_cache(path, "workstation-a", warn=warnings.append)
            self.assertEqual(cache["cache_version"], sync_board.CACHE_VERSION)
            self.assertEqual(cache["items"], {})
            self.assertTrue(warnings)


class MediaCacheCleanupTests(unittest.TestCase):
    def test_prune_only_unlinks_hash_named_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_path = Path(tmp) / "workstation-a.json"
            media_dir = Path(tmp) / "media"
            media_dir.mkdir()
            stale = media_dir / ("a" * 64 + ".webp")
            stale.write_bytes(b"stale")
            stale_png = media_dir / ("b" * 64 + ".png")
            stale_png.write_bytes(b"stale")
            kept_ref = media_dir / ("c" * 64 + ".webp")
            kept_ref.write_bytes(b"live")
            notes = media_dir / "notes.txt"
            notes.write_text("keep me", encoding="utf-8")
            wrong_name = media_dir / ("d" * 63 + ".webp")
            wrong_name.write_bytes(b"keep")
            uppercase = media_dir / ("E" * 64 + ".webp")
            uppercase.write_bytes(b"keep")
            cache = {
                "cache_version": sync_board.CACHE_VERSION,
                "host_id": "workstation-a",
                "items": {
                    "10": cache_item(
                        local_media={"c" * 64: {"upload_path": str(kept_ref)}},
                    )
                },
                "media_cache": {},
            }
            sync_board.prune_cache(cache, [raw_item(number=10)], cache_path)
            self.assertFalse(stale.exists())
            self.assertFalse(stale_png.exists())
            self.assertTrue(kept_ref.exists())
            self.assertTrue(notes.exists())
            self.assertTrue(wrong_name.exists())
            self.assertTrue(uppercase.exists())


class ReferenceTests(unittest.TestCase):
    def test_extracts_and_classifies_links_and_text(self):
        item = raw_item(
            description="See https://github.com/acme/repo/pull/9 and https://github.com/acme/repo/commit/abcdef1234567 and https://example.com/live.",
            links=[{"kind": "pr", "ref": "acme/repo#7", "title": "PR title"}],
        )
        refs = sync_board.build_references(item, [])
        by_kind = {(ref["kind"], ref["label"]) for ref in refs}
        self.assertIn(("github_pr", "acme/repo#7"), by_kind)
        self.assertIn(("github_pr", "acme/repo#9"), by_kind)
        self.assertIn(("github_commit", "acme/repo@abcdef1"), by_kind)
        self.assertIn(("url", "https://example.com/live"), by_kind)
        self.assertEqual(len(refs), len({ref["url"] for ref in refs}))

    def test_tag_url_classifies(self):
        refs = sync_board.build_references(raw_item(description="See https://github.com/acme/repo/releases/tag/v1.2.3"), [])
        self.assertEqual(refs[0]["kind"], "github_tag")
        self.assertEqual(refs[0]["label"], "acme/repo@v1.2.3")


class CompressionTests(unittest.TestCase):
    def test_mocked_pillow_compression_shrinks_to_webp_and_uploads_it(self):
        original = png_bytes(120)
        compressed = webp_bytes(32)
        with mock.patch.object(sync_board, "_compress_with_pillow", return_value=compressed) as pillow:
            upload, mime, name = sync_board.optimize_media_bytes(original, "screenshot.png")
            self.assertTrue(pillow.called)
            self.assertEqual(upload, compressed)
            self.assertEqual(mime, "image/webp")
            self.assertEqual(name, "screenshot.webp")

            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "screenshot.png"
                path.write_bytes(original)
                artifact_dir = Path(tmp) / "artifacts"
                ref, local = sync_board.prepare_local_image(
                    str(path),
                    max_width=800,
                    quality=82,
                    compress_enabled=True,
                    max_bytes=1024 * 1024,
                    media_cache={},
                    artifact_dir=artifact_dir,
                )
                digest = hashlib.sha256(compressed).hexdigest()
                self.assertEqual(ref["sha256"], digest)
                self.assertEqual(ref["mime"], "image/webp")
                self.assertEqual(ref["name"], "screenshot.webp")
                self.assertTrue(Path(local["upload_path"]).is_file())
                self.assertNotEqual(local["upload_path"], str(path))

                captured = {}

                def opener(request, timeout=0):
                    captured["url"] = request.full_url
                    captured["headers"] = {key.lower(): value for key, value in request.headers.items()}
                    captured["data"] = request.data
                    return FakeResponse(200, '{"ok":true}')

                status, _body = sync_board.upload_media(
                    "https://fleet.example.com", digest, local, "token", 5, opener=opener
                )
                self.assertEqual(status, 200)
                self.assertEqual(captured["data"], compressed)
                self.assertEqual(captured["headers"]["content-type"], "image/webp")
                self.assertTrue(captured["url"].endswith("/api/ingest/media/" + digest))

    def test_fallback_when_pillow_unavailable_or_not_smaller(self):
        original = png_bytes(120)
        with mock.patch.object(sync_board, "_compress_with_pillow", return_value=None), mock.patch.object(
            sync_board, "_compress_with_cwebp", return_value=None
        ):
            upload, mime, name = sync_board.optimize_media_bytes(original, "screenshot.png")
        self.assertEqual(upload, original)
        self.assertEqual(mime, "image/png")
        self.assertEqual(name, "screenshot.png")

        with mock.patch.object(sync_board, "_compress_with_pillow", return_value=webp_bytes(4096)):
            upload, mime, _name = sync_board.optimize_media_bytes(original, "screenshot.png")
        self.assertEqual(upload, original)
        self.assertEqual(mime, "image/png")

    def test_no_media_compress_bypasses_optimization(self):
        original = png_bytes(120)
        compressed = webp_bytes(32)
        with mock.patch.object(sync_board, "_compress_with_pillow", return_value=compressed) as pillow:
            upload, mime, _name = sync_board.optimize_media_bytes(original, "screenshot.png", compress_enabled=False)
            self.assertFalse(pillow.called)
        self.assertEqual(upload, original)
        self.assertEqual(mime, "image/png")
        self.assertTrue(sync_board.parse_args(["--no-media-compress"]).no_media_compress)


class VMMediaMetricsTests(unittest.TestCase):
    def test_media_gauges_are_pushed(self):
        payload = sync_board.build_payload([raw_item()], [], host_id="workstation-a", synced_at_utc="2026-12-12T20:15:00Z")
        lines = sync_board.board_prometheus_lines(
            payload, {"bytes": 4096, "count": 2, "quota_bytes": 536870912}
        )
        self.assertIn('fleet_board_media_bytes{host_id="workstation-a"} 4096 1797106500000', lines)
        self.assertIn('fleet_board_media_count{host_id="workstation-a"} 2 1797106500000', lines)
        self.assertIn('fleet_board_media_quota_bytes{host_id="workstation-a"} 536870912 1797106500000', lines)
