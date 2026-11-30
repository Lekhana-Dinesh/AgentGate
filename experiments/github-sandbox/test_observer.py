import io
import unittest
from unittest.mock import patch

import httpx

from sandbox import (
    FIXTURE_BASE,
    FIXTURE_BOT,
    ISSUE_PATH,
    SandboxError,
    api,
    body_for,
    main,
    mode,
    observe_comments,
)

MARKER = "agentgate-sandbox-normal-" + "a" * 32
BODY = body_for(MARKER)


def comment(
    identifier=1, *, body=BODY, login=FIXTURE_BOT, issue_url=FIXTURE_BASE + ISSUE_PATH
):
    return {
        "id": identifier,
        "body": body,
        "user": {"login": login},
        "issue_url": issue_url,
    }


class ObserverTests(unittest.TestCase):
    def test_live_repository_must_be_explicit_and_path_safe(self):
        with patch.dict("os.environ", {"SANDBOX_MODE": "live"}):
            for invalid in ("", "wrong/repository", "org%2fother/agentgate-sandbox"):
                with (
                    patch("sandbox.REPOSITORY", invalid),
                    self.assertRaises(SandboxError),
                ):
                    mode()
            with patch("sandbox.REPOSITORY", "example-org/agentgate-sandbox"):
                self.assertEqual(mode(), "live")

    def observe(self, handler, comment_id=None):
        with (
            patch("sandbox.provider_base", return_value=FIXTURE_BASE),
            httpx.Client(
                base_url=FIXTURE_BASE, transport=httpx.MockTransport(handler)
            ) as client,
        ):
            return observe_comments(client, MARKER, BODY, comment_id, FIXTURE_BOT)

    def test_reconciles_without_a_receipt(self):
        result = self.observe(lambda _: httpx.Response(200, json=[comment()]))
        self.assertEqual(
            result,
            {
                "marker": MARKER,
                "matching_comment_ids": [1],
                "observation": "one_match",
                "receipt_id_matches": None,
            },
        )

    def test_checks_returned_receipt_id(self):
        result = self.observe(
            lambda _: httpx.Response(200, json=comment(2)), comment_id=1
        )
        self.assertEqual(result["reason"], "receipt_identity_mismatch")
        self.assertFalse(result["receipt_id_matches"])

    def test_requires_receipt_to_appear_in_issue_listing(self):
        result = self.observe(
            lambda req: httpx.Response(
                200, json=comment() if req.url.path.endswith("/1") else [comment(2)]
            ),
            comment_id=1,
        )
        self.assertEqual(
            (result["observation"], result["reason"]),
            ("inconclusive", "receipt_missing_from_issue_listing"),
        )

    def test_no_match_is_unresolved(self):
        self.assertEqual(
            self.observe(lambda _: httpx.Response(200, json=[]))["observation"],
            "unresolved",
        )

    def test_same_marker_with_wrong_fields_is_mismatch(self):
        for conflicting in (
            comment(login="different"),
            comment(body=f"{BODY} edited"),
            comment(issue_url="http://fixture/another-issue"),
        ):
            with self.subTest(conflicting=conflicting):
                result = self.observe(lambda _: httpx.Response(200, json=[conflicting]))
                self.assertEqual(result["observation"], "mismatch")
                self.assertEqual(result["mismatched_comment_ids"], [1])

    def test_reports_duplicate_distinct_ids(self):
        result = self.observe(
            lambda _: httpx.Response(200, json=[comment(2), comment()])
        )
        self.assertEqual(
            (result["observation"], result["matching_comment_ids"]),
            ("duplicate_matches", [1, 2]),
        )

    def test_pages_fixed_issue_and_ignores_untrusted_link_destination(self):
        visited = []

        def respond(request):
            self.assertEqual(str(request.url.host), "fixture")
            self.assertEqual(request.url.path, f"{ISSUE_PATH}/comments")
            page = request.url.params["page"]
            visited.append(page)
            headers = (
                {"Link": '<https://untrusted.example/another-path>; rel="next"'}
                if page == "1"
                else {}
            )
            return httpx.Response(
                200, json=[comment()] if page == "1" else [], headers=headers
            )

        result = self.observe(respond)
        self.assertEqual(visited, ["1", "2", "1", "2"])
        self.assertEqual(result["observation"], "one_match")

    def test_repeated_id_is_inconclusive_even_when_the_body_matches(self):
        for overlap in (comment(), comment(body="edited")):
            with self.subTest(overlap=overlap):

                def respond(request):
                    if request.url.params["page"] == "1":
                        return httpx.Response(
                            200,
                            json=[comment()],
                            headers={"Link": '<https://fixture/next>; rel="next"'},
                        )
                    return httpx.Response(200, json=[overlap])

                self.assertEqual(self.observe(respond)["reason"], "repeated_comment_id")

    def test_two_complete_listings_must_agree(self):
        snapshots = iter([[comment()], []])
        result = self.observe(lambda _: httpx.Response(200, json=next(snapshots)))
        self.assertEqual(result["reason"], "issue_listing_changed")

    def test_receipt_and_stable_listing_must_agree(self):
        result = self.observe(
            lambda req: httpx.Response(
                200,
                json=comment(body="old body")
                if req.url.path.endswith("/1")
                else [comment()],
            ),
            comment_id=1,
        )
        self.assertEqual(result["reason"], "receipt_differs_from_issue_listing")

    def test_receipt_can_be_verified_or_stably_contradicted(self):
        for item, outcome in (
            (comment(), "one_match"),
            (comment(login="wrong"), "mismatch"),
        ):
            with self.subTest(outcome=outcome):
                result = self.observe(
                    lambda req: httpx.Response(
                        200, json=item if req.url.path.endswith("/1") else [item]
                    ),
                    comment_id=1,
                )
                self.assertEqual(result["observation"], outcome)

    def test_redirect_is_never_followed(self):
        def handler(req):
            self.assertEqual(req.method, "GET")
            self.assertEqual(req.url.host, "fixture")
            return httpx.Response(
                302, headers={"Location": "https://untrusted.example"}
            )

        with (
            patch("sandbox.provider_base", return_value=FIXTURE_BASE),
            httpx.Client(
                base_url=FIXTURE_BASE,
                follow_redirects=True,
                transport=httpx.MockTransport(handler),
            ) as client,
        ):
            result = observe_comments(client, MARKER, BODY, 1, FIXTURE_BOT)
        self.assertEqual(result["reason"], "unexpected_http_status")

    def test_partial_pagination_does_not_confirm_a_match(self):
        result = self.observe(
            lambda req: httpx.Response(
                200,
                json=[comment(int(req.url.params["page"]))],
                headers={"Link": '<https://fixture/next>; rel="next"'},
            )
        )
        self.assertEqual(
            (result["observation"], result["reason"], result["matching_comment_ids"]),
            ("inconclusive", "page_limit_reached", []),
        )

    def test_permission_and_provider_errors_stay_distinct(self):
        for status, headers, outcome, reason in (
            (206, {}, "inconclusive", "unexpected_http_status"),
            (401, {}, "permission_error", "permission_denied"),
            (403, {}, "permission_error", "permission_denied"),
            (403, {"x-ratelimit-remaining": "0"}, "inconclusive", "rate_limited"),
            (404, {}, "inconclusive", "resource_missing_or_hidden"),
            (429, {}, "inconclusive", "rate_limited"),
            (503, {}, "inconclusive", "unexpected_http_status"),
        ):
            with self.subTest(status=status, headers=headers):
                result = self.observe(lambda _: httpx.Response(status, headers=headers))
                self.assertEqual(
                    (result["observation"], result["reason"]), (outcome, reason)
                )

    def test_malformed_payload_and_timeout_are_inconclusive(self):
        def timeout(request):
            raise httpx.ReadTimeout("synthetic-sensitive-header", request=request)

        self.assertEqual(self.observe(timeout)["reason"], "transport_error")
        self.assertNotIn("synthetic-sensitive-header", str(self.observe(timeout)))
        self.assertEqual(
            self.observe(lambda _: httpx.Response(200, json=[{"id": 1}]))["reason"],
            "invalid_provider_payload",
        )

    def test_control_plane_error_omits_untrusted_error_code(self):
        with httpx.Client(
            base_url=FIXTURE_BASE,
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    403, json={"error": {"code": "synthetic-sensitive-header"}}
                )
            ),
        ) as client:
            with self.assertRaisesRegex(Exception, r"^AgentGate returned HTTP 403\.$"):
                api(client, "GET", "/")

    def test_cli_omits_unexpected_exception_text(self):
        with (
            patch("sys.argv", ["sandbox.py", "observe", MARKER]),
            patch.dict("os.environ", {"SANDBOX_MODE": "live"}),
            patch("sys.stdin", io.StringIO('{"token":"synthetic-value"}')),
            patch("sandbox.observe", side_effect=ValueError("synthetic-value")),
            self.assertRaises(SystemExit) as exit_status,
        ):
            main()
        self.assertEqual(
            exit_status.exception.code,
            "Sandbox command failed before producing a result.",
        )


if __name__ == "__main__":
    unittest.main()
