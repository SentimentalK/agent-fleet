"""Unit tests for tools/sync_board.py."""

from __future__ import annotations

import io
import json
import sys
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
        ):
            self.assertIsNone(sync_board.sanitize_url(value), value)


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
