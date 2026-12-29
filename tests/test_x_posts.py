import json
import ssl
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from tg_notification.errors import XFeedError
from tg_notification.x_posts import (
    SyndicationXTimelineReader,
    X_SYNDICATION_USER_AGENT,
    XPost,
    detect_products,
    is_reset_announcement,
    normalize_x_handle,
    parse_rss_or_atom,
    parse_retry_after,
    parse_syndication_html,
    parse_x_api_tweets_json,
    parse_x_handles,
)


class XHandleParsingTests(unittest.TestCase):
    def test_normalize_and_deduplicate_handles(self) -> None:
        self.assertEqual(normalize_x_handle("@thsottiaux"), "thsottiaux")
        self.assertEqual(
            parse_x_handles("@thsottiaux, _mohansolo, THSOTTIAUX, "),
            ("thsottiaux", "_mohansolo"),
        )

    def test_rejects_invalid_handle(self) -> None:
        with self.assertRaises(ValueError):
            normalize_x_handle("bad-handle!")
        with self.assertRaises(ValueError):
            normalize_x_handle("a" * 16)


class XResetMatchingTests(unittest.TestCase):
    def _post(
        self,
        text: str,
        *,
        handle: str = "thsottiaux",
        is_retweet: bool = False,
        is_reply_to_other: bool = False,
    ) -> XPost:
        return XPost(
            id="100",
            handle=handle,
            text=text,
            url=f"https://x.com/{handle}/status/100",
            is_retweet=is_retweet,
            is_reply_to_other=is_reply_to_other,
        )

    def test_matches_quota_and_global_reset_announcements(self) -> None:
        positives = [
            "We just reset all Codex rate limits for everyone!",
            "Global quota reset is live for all Antigravity users.",
            "Banked reset now available for ChatGPT Plus and Pro.",
            "Weekly usage limits have been refreshed for Gemini.",
            "Resetting everyone's usage now — enjoy!",
            "All 5-hour limits are reset.",
            "Just did a reset for all Codex users!",
            "Fresh quota rolling out for Gemini right now.",
            "Ready for the weekend? We just reset everyone's Antigravity quota!",
            "Plus reset got a bit stuck, but done now. Tomorrow there is another one to celebrate the holidays. Lands by 4pm PST.",
            "We thought about shipping some spyware, but instead we're going to stick to the script and ship a reset by 4pm PST. Enjoy.",
            "Pro reset is live now!",
            "Dropping a holiday reset later today.",
        ]
        for text in positives:
            with self.subTest(text=text):
                self.assertTrue(is_reset_announcement(self._post(text)))

    def test_ignores_unrelated_and_non_quota_resets(self) -> None:
        negatives = [
            "Please reset your password if you suspect unauthorized access.",
            "A factory reset will erase local settings.",
            "Use git reset --hard to discard uncommitted changes.",
            "New Codex release is live today with faster sandboxes!",
            "We added a reset button to the settings form.",
            "RT @someone: We just reset all Codex rate limits!",
            "Limits reset every 5 hours on Pro.",
            "Our rate limits reset automatically every 5 hours.",
            "No global reset today.",
            "No Plus reset today.",
            "We won't ship a reset today.",
            "We shipped a password reset flow today.",
            "We did not reset Codex rate limits.",
            "Should we do a global quota reset?",
            "Read more at https://blog.example.com/codex-quota-reset",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertFalse(is_reset_announcement(self._post(text)))

    def test_ignores_retweets_and_replies_to_others(self) -> None:
        self.assertFalse(
            is_reset_announcement(
                self._post("We just reset all Codex limits!", is_retweet=True)
            )
        )
        self.assertFalse(
            is_reset_announcement(
                self._post("We just reset all Codex limits!", is_reply_to_other=True)
            )
        )

    def test_detects_products_from_text_or_account_default(self) -> None:
        self.assertEqual(
            detect_products(self._post("Resetting Codex and ChatGPT limits")),
            ("Codex", "ChatGPT"),
        )
        self.assertEqual(
            detect_products(self._post("Global reset is live!", handle="_mohansolo")),
            ("Antigravity", "Gemini"),
        )
        self.assertEqual(
            detect_products(self._post("Global reset is live!", handle="unknown")),
            (),
        )
        self.assertEqual(
            detect_products(
                self._post(
                    "Global reset! https://example.com/gemini-vs-codex",
                    handle="antigravity",
                )
            ),
            ("Antigravity",),
        )


class XFeedParsingTests(unittest.TestCase):
    def test_parses_syndication_next_data_and_flags_retweets_and_replies(self) -> None:
        payload = {
            "props": {
                "pageProps": {
                    "timeline": {
                        "entries": [
                            {
                                "type": "tweet",
                                "content": {
                                    "tweet": {
                                        "id_str": "200",
                                        "created_at": "Tue Dec 22 16:00:00 +0000 2026",
                                        "full_text": "We just reset all Codex limits &amp; quotas!",
                                        "user": {"screen_name": "thsottiaux"},
                                    }
                                },
                            },
                            {
                                "type": "tweet",
                                "content": {
                                    "tweet": {
                                        "id_str": "201",
                                        "created_at": "Tue Dec 22 16:05:00 +0000 2026",
                                        "full_text": "Reset everyone",
                                        "user": {"screen_name": "other_user"},
                                    }
                                },
                            },
                            {
                                "type": "tweet",
                                "content": {
                                    "tweet": {
                                        "id_str": "202",
                                        "created_at": "Tue Dec 22 16:10:00 +0000 2026",
                                        "full_text": "Reply to someone else",
                                        "in_reply_to_screen_name": "someone_else",
                                        "user": {"screen_name": "thsottiaux"},
                                    }
                                },
                            },
                        ]
                    }
                }
            }
        }
        html = f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'

        posts = parse_syndication_html("thsottiaux", html)

        self.assertEqual([post.id for post in posts], ["200", "201", "202"])
        self.assertEqual(posts[0].text, "We just reset all Codex limits & quotas!")
        self.assertEqual(
            posts[0].published_at,
            datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc),
        )
        self.assertFalse(posts[0].is_retweet)
        self.assertTrue(posts[1].is_retweet)
        self.assertTrue(posts[2].is_reply_to_other)

    def test_syndication_missing_next_data_raises_feed_error(self) -> None:
        with self.assertRaises(XFeedError):
            parse_syndication_html("thsottiaux", "<html>no data</html>")

    def test_syndication_missing_timeline_entries_raises_feed_error(self) -> None:
        shell_html = '<script id="__NEXT_DATA__" type="application/json">{"props":{"pageProps":{}}}</script>'
        with self.assertRaises(XFeedError):
            parse_syndication_html("thsottiaux", shell_html)

    def test_parses_x_api_v2_payload(self) -> None:
        payload = {
            "data": [
                {
                    "id": "301",
                    "author_id": "10",
                    "created_at": "2026-12-22T16:15:00Z",
                    "text": "Global Antigravity quota reset complete!",
                },
                {
                    "id": "302",
                    "author_id": "10",
                    "in_reply_to_user_id": "99",
                    "created_at": "2026-12-22T16:16:00Z",
                    "text": "We reset limits",
                    "referenced_tweets": [{"type": "replied_to", "id": "1"}],
                },
            ]
        }

        posts = parse_x_api_tweets_json("_mohansolo", payload)

        self.assertEqual([post.id for post in posts], ["301", "302"])
        self.assertFalse(posts[0].is_reply_to_other)
        self.assertTrue(posts[1].is_reply_to_other)

    def test_x_api_v2_empty_result_vs_error_payload(self) -> None:
        self.assertEqual(
            parse_x_api_tweets_json("thsottiaux", {"meta": {"result_count": 0}}),
            (),
        )
        with self.assertRaises(XFeedError):
            parse_x_api_tweets_json(
                "thsottiaux",
                {"errors": [{"title": "Not Found Error", "detail": "User suspended"}]},
            )

    def test_parses_rss_feed(self) -> None:
        rss = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Global reset</title>
            <link>https://x.com/antigravity/status/401</link>
            <description><![CDATA[<p>Global Gemini quota reset is live!</p>]]></description>
            <pubDate>Tue, 22 Dec 2026 16:20:00 GMT</pubDate>
          </item>
          <item>
            <title>RT by @antigravity: old</title>
            <link>https://x.com/antigravity/status/402</link>
            <description>Quota reset</description>
          </item>
        </channel></rss>"""

        posts = parse_rss_or_atom("antigravity", rss)

        self.assertEqual([post.id for post in posts], ["402", "401"])
        by_id = {post.id: post for post in posts}
        self.assertEqual(by_id["401"].text, "Global Gemini quota reset is live!")
        self.assertEqual(by_id["401"].url, "https://x.com/antigravity/status/401")
        self.assertFalse(by_id["401"].is_retweet)
        self.assertTrue(by_id["402"].is_retweet)

    def test_rss_extracts_quoted_blocks_and_rejects_xhtml_error_pages(self) -> None:
        rss_with_blockquote = """<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Holiday update</title>
            <link>https://x.com/antigravity/status/403</link>
            <description><![CDATA[<p>Happy Holidays!</p><blockquote>Varun Mohan (@_mohansolo): Global Antigravity quota reset!</blockquote>]]></description>
          </item>
          <item>
            <title>Clarification</title>
            <link>https://x.com/thsottiaux/status/404</link>
            <description><![CDATA[<p>No global reset today.</p><blockquote>Global Codex quota reset!</blockquote>]]></description>
          </item>
          <item>
            <title>RSSHub quote</title>
            <link>https://x.com/antigravity/status/405</link>
            <description><![CDATA[Happy Holidays!<br><div class="rsshub-quote"><a href="https://x.com/_mohansolo/status/999">@_mohansolo</a>: Giving everyone a fresh quota reset for the holidays!</div>]]></description>
          </item>
        </channel></rss>"""
        posts = parse_rss_or_atom("antigravity", rss_with_blockquote)
        self.assertEqual([post.id for post in posts], ["403", "404", "405"])

        self.assertEqual(posts[0].text, "Happy Holidays!")
        self.assertEqual(posts[0].quoted_handle, "_mohansolo")
        self.assertIn("Global Antigravity quota reset!", posts[0].quoted_text or "")
        self.assertTrue(is_reset_announcement(posts[0]))

        self.assertEqual(posts[1].text, "No global reset today.")
        self.assertFalse(is_reset_announcement(posts[1]))

        self.assertEqual(posts[2].text, "Happy Holidays!")
        self.assertEqual(posts[2].quoted_handle, "_mohansolo")
        self.assertIn("fresh quota reset", posts[2].quoted_text or "")
        self.assertTrue(is_reset_announcement(posts[2]))

        with self.assertRaises(XFeedError):
            parse_rss_or_atom("thsottiaux", "<html><body>Rate limited</body></html>")

    def test_parses_atom_alternate_link_and_canonicalizes_nitter_url(self) -> None:
        atom = """<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom">
          <entry>
            <id>tag:nitter.example,2026:thsottiaux/status/501</id>
            <link rel="enclosure" href="https://nitter.example/media/1.png"/>
            <link rel="alternate" href="https://nitter.example/thsottiaux/status/501"/>
            <title>Reset</title>
            <content>We just reset Codex limits!</content>
            <updated>2026-12-22T16:30:00Z</updated>
          </entry>
        </feed>"""

        posts = parse_rss_or_atom("thsottiaux", atom)

        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].id, "501")
        self.assertEqual(posts[0].url, "https://x.com/thsottiaux/status/501")

    def test_prefers_note_tweet_text_in_api_and_syndication(self) -> None:
        api_payload = {
            "data": [
                {
                    "id": "601",
                    "text": "Short truncated teaser...",
                    "note_tweet": {"text": "Long post ending with: all Gemini limits reset!"},
                }
            ]
        }
        api_posts = parse_x_api_tweets_json("GeminiApp", api_payload)
        self.assertTrue(is_reset_announcement(api_posts[0]))

        syn_payload = {
            "props": {
                "pageProps": {
                    "timeline": {
                        "entries": [
                            {
                                "content": {
                                    "tweet": {
                                        "id_str": "602",
                                        "full_text": "Short teaser...",
                                        "note_tweet": {
                                            "note_tweet_results": {
                                                "result": {
                                                    "text": "Full note: global Codex quota reset!"
                                                }
                                            }
                                        },
                                        "user": {"screen_name": "thsottiaux"},
                                    }
                                }
                            }
                        ]
                    }
                }
            }
        }
        syn_html = f'<script id="__NEXT_DATA__" type="application/json">{json.dumps(syn_payload)}</script>'
        syn_posts = parse_syndication_html("thsottiaux", syn_html)
        self.assertTrue(is_reset_announcement(syn_posts[0]))

    def test_parse_retry_after_handles_seconds_and_invalid_values(self) -> None:
        self.assertEqual(parse_retry_after("120"), 120.0)
        self.assertEqual(parse_retry_after("99999"), 3600.0)
        self.assertIsNone(parse_retry_after(""))
        self.assertIsNone(parse_retry_after("not-a-date"))


class SyndicationReaderHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_syndication_reader_passes_browser_user_agent_and_verified_ssl_context(
        self,
    ) -> None:
        syn_payload = {"props": {"pageProps": {"timeline": {"entries": []}}}}
        body = (
            f'<script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(syn_payload)}</script>"
        )
        captured: dict[str, object] = {}

        class _FakeResponse:
            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self, _limit: int) -> bytes:
                return body.encode("utf-8")

        def fake_urlopen(request, *, timeout=None, context=None):  # noqa: ANN001
            captured["user_agent"] = request.get_header("User-agent")
            captured["context"] = context
            return _FakeResponse()

        reader = SyndicationXTimelineReader()
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            posts = await reader.fetch_posts("thsottiaux")

        self.assertEqual(posts, ())
        self.assertEqual(captured["user_agent"], X_SYNDICATION_USER_AGENT)
        ssl_ctx = captured["context"]
        self.assertIsInstance(ssl_ctx, ssl.SSLContext)
        self.assertTrue(ssl_ctx.check_hostname)
        self.assertEqual(ssl_ctx.verify_mode, ssl.CERT_REQUIRED)


class XQuotedTweetTests(unittest.TestCase):
    def test_parses_syndication_quoted_status_and_matches_reset(self) -> None:
        syn_payload = {
            "props": {
                "pageProps": {
                    "timeline": {
                        "entries": [
                            {
                                "content": {
                                    "tweet": {
                                        "id_str": "2136234006907883978",
                                        "full_text": "A holiday surprise is waiting in the Antigravity app https://t.co/abc",
                                        "created_at": "Thu Dec 24 22:54:11 +0000 2026",
                                        "user": {"screen_name": "antigravity"},
                                        "quoted_status": {
                                            "id_str": "2136233307503525904",
                                            "full_text": "Santa is in town with gifts, resetting Gemini quota on Antigravity",
                                            "permalink": "/_mohansolo/status/2136233307503525904",
                                            "user": {"screen_name": "_mohansolo"},
                                        },
                                    }
                                }
                            }
                        ]
                    }
                }
            }
        }
        body = (
            f'<script id="__NEXT_DATA__" type="application/json">'
            f"{json.dumps(syn_payload)}</script>"
        )
        posts = parse_syndication_html("antigravity", body)
        self.assertEqual(len(posts), 1)
        post = posts[0]
        self.assertEqual(post.quoted_handle, "_mohansolo")
        self.assertIn("resetting Gemini quota on Antigravity", post.quoted_text or "")
        self.assertTrue(is_reset_announcement(post))
        self.assertEqual(detect_products(post), ("Antigravity", "Gemini"))

    def test_outer_negation_blocks_quoted_reset_match(self) -> None:
        post = XPost(
            id="900",
            handle="antigravity",
            text="To clarify, we are not resetting quotas today.",
            url="https://x.com/antigravity/status/900",
            quoted_text="Global quota reset for Antigravity!",
            quoted_handle="_mohansolo",
        )
        self.assertFalse(is_reset_announcement(post))

    def test_skips_quote_only_match_when_quoted_handle_is_already_monitored(self) -> None:
        quote_only = XPost(
            id="901",
            handle="antigravity",
            text="Share what you are building below!",
            url="https://x.com/antigravity/status/901",
            quoted_text="Resetting Gemini quota again for all Antigravity users!",
            quoted_handle="_mohansolo",
        )
        self.assertFalse(
            is_reset_announcement(
                quote_only, monitored_handles=("antigravity", "_mohansolo")
            )
        )
        self.assertTrue(
            is_reset_announcement(
                quote_only, monitored_handles=("antigravity", "thsottiaux")
            )
        )

        outer_also_announces = XPost(
            id="902",
            handle="thsottiaux",
            text="Plus reset got a bit stuck, but done now.",
            url="https://x.com/thsottiaux/status/902",
            quoted_text="It is time",
            quoted_handle="thsottiaux",
        )
        self.assertTrue(
            is_reset_announcement(
                outer_also_announces, monitored_handles=("thsottiaux", "_mohansolo")
            )
        )

    def test_parses_x_api_v2_quoted_tweet_from_includes(self) -> None:
        payload = {
            "data": [
                {
                    "id": "801",
                    "author_id": "10",
                    "created_at": "2026-12-24T22:54:11.000Z",
                    "text": "Holiday surprise in the app!",
                    "referenced_tweets": [{"type": "quoted", "id": "800"}],
                }
            ],
            "includes": {
                "tweets": [
                    {
                        "id": "800",
                        "author_id": "20",
                        "text": "Resetting Gemini quota on Antigravity for everyone.",
                    }
                ],
                "users": [
                    {"id": "20", "username": "_mohansolo"},
                ],
            },
        }
        posts = parse_x_api_tweets_json("antigravity", payload)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0].quoted_handle, "_mohansolo")
        self.assertIn("Resetting Gemini quota", posts[0].quoted_text or "")
        self.assertTrue(is_reset_announcement(posts[0]))
        self.assertEqual(detect_products(posts[0]), ("Antigravity", "Gemini"))


if __name__ == "__main__":
    unittest.main()
