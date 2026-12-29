"""X (Twitter) post fetching, normalization, and reset-announcement matching."""

import asyncio
import html
import json
import re
import ssl
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Mapping, Protocol

from .errors import XFeedError

DEFAULT_X_ANNOUNCEMENT_AI_RESET_ACCOUNTS: tuple[str, ...] = (
    "thsottiaux",
    "_mohansolo",
    "antigravity",
    "OpenAIDevs",
    "ChatGPTapp",
    "GeminiApp",
)
DEFAULT_X_ANNOUNCEMENT_AI_RESET_POLL_MINUTES = 5
X_HTTP_TIMEOUT_SECONDS = 20.0
MAX_RESPONSE_BYTES = 5_000_000
MAX_RETRY_AFTER_SECONDS = 3600.0
X_USER_AGENT = "Mozilla/5.0 (compatible; tg-notification/0.1)"
X_SYNDICATION_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
# Narrow ECDHE-GCM cipher list avoids OpenSSL's default ClientHello fingerprint
# that X/Cloudflare syndication throttles with HTTP 429.
X_SYNDICATION_CIPHERS = (
    "ECDHE-ECDSA-AES128-GCM-SHA256:"
    "ECDHE-RSA-AES128-GCM-SHA256:"
    "ECDHE-ECDSA-AES256-GCM-SHA384:"
    "ECDHE-RSA-AES256-GCM-SHA384"
)
X_SYNDICATION_URL_TEMPLATE = (
    "https://syndication.twitter.com/srv/timeline-profile/screen-name/{handle}"
)
X_API_BASE_URL = "https://api.x.com/2"

_HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,15}$")
_NEXT_DATA_PATTERN = re.compile(
    r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)
_HTML_TAG_PATTERN = re.compile(r"<[^>]+>")
_RSS_QUOTE_BLOCK_PATTERN = re.compile(
    r"<blockquote\b[^>]*>(.*?)</blockquote>|"
    r"<div\b[^>]*class=[\"'][^\"']*\brsshub-quote\b[^\"']*[\"'][^>]*>(.*?)</div>",
    re.DOTALL | re.IGNORECASE,
)
_QUOTED_HANDLE_MENTION_PATTERN = re.compile(
    r"(?:\(\s*@([A-Za-z0-9_]{1,15})\s*\)|^@([A-Za-z0-9_]{1,15})\s*:)",
    re.IGNORECASE,
)
_URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)
_WHITESPACE_PATTERN = re.compile(r"\s+")
_SENTENCE_SPLIT_PATTERN = re.compile(r"(?<=[.!?])\s+")
_TWITTER_CREATED_AT_FORMAT = "%a %b %d %H:%M:%S %z %Y"
_STATUS_ID_FROM_URL_PATTERN = re.compile(r"/status/(\d+)")

_ACCOUNT_DEFAULT_PRODUCTS: dict[str, tuple[str, ...]] = {
    "thsottiaux": ("Codex", "ChatGPT"),
    "_mohansolo": ("Antigravity", "Gemini"),
    "antigravity": ("Antigravity",),
    "openaidevs": ("Codex", "ChatGPT"),
    "chatgptapp": ("ChatGPT",),
    "geminiapp": ("Gemini",),
}

_PRODUCT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Codex", re.compile(r"\bcodex\b", re.IGNORECASE)),
    ("ChatGPT", re.compile(r"\bchat\s*gpt\b", re.IGNORECASE)),
    ("Antigravity", re.compile(r"\bantigravity\b", re.IGNORECASE)),
    ("Gemini", re.compile(r"\bgemini\b", re.IGNORECASE)),
)

_NEGATED_RESET_PATTERN = re.compile(
    r"\b(?:no|not|never|haven'?t|hasn'?t|didn'?t|won'?t|aren'?t|isn'?t|"
    r"without(?:\s+a|\s+any)?)\s+(?:\w+\s+){0,2}"
    r"(?:global\s+resets?|banked\s+resets?|resets?|resetting|refreshed|replenished|restored)\b",
    re.IGNORECASE,
)

_EXCLUDED_RESET_PATTERN = re.compile(
    r"\b(?:"
    r"password\s+resets?|reset(?:ting)?\s+(?:your\s+)?password|"
    r"factory\s+resets?|hard\s+resets?|git\s+reset|"
    r"reset\s+(?:link|email|token|code|2fa|mfa|css|button|form)|"
    r"resets?\s+automatically\s+every\b"
    r")\b",
    re.IGNORECASE,
)

_EXPLICIT_RESET_PHRASE_PATTERN = re.compile(
    r"\b(?:"
    r"global\s+resets?|"
    r"banked\s+resets?|"
    r"(?:plus|pro|team|enterprise|business|free|holiday|bonus|another|one\s+more)\s+resets?|"
    r"(?:ship(?:ping|ped)?|drop(?:ping|ped)?|push(?:ing|ed)?|send(?:ing)?|sent|"
    r"trigger(?:ing|ed)?|do(?:ing)?|did)\s+(?:a|an|another|one\s+more|the)\s+(?:\w+\s+)?resets?|"
    r"resets?\s+(?:is\s+|are\s+)?(?:live|done|complete|completed|rolling\s+out|landing|coming|"
    r"by\s+\d+(?::\d+)?(?:\s*(?:am|pm))?)|"
    r"full\s+(?:quota|usage|rate[\s-]?limit|limit)\s+resets?|"
    r"fresh\s+(?:quota|quotas|usage|limits?|allowance)|"
    r"(?:quota|quotas|usage|rate[\s-]?limits?|limits?|allowances?)\s+(?:has\s+been\s+|have\s+been\s+|are\s+|is\s+)?reset|"
    r"reset(?:ting)?\s+(?:everyone(?:'s|s)?|all(?:\s+\w+){0,3}\s+(?:quotas?|usage|rate[\s-]?limits?|limits?|allowances?|users?))|"
    r"reset(?:ting)?\s+(?:your\s+|the\s+|our\s+)?(?:quotas?|usage|rate[\s-]?limits?|limits?|allowances?)|"
    r"(?:5h|5[\s-]?hour|five[\s-]?hour|weekly)\s+resets?"
    r")\b",
    re.IGNORECASE,
)

_RESET_VERB_PATTERN = re.compile(
    r"\b(?:reset|resets|resetting|refreshed|replenished|restored)\b",
    re.IGNORECASE,
)

_QUOTA_CONTEXT_PATTERN = re.compile(
    r"\b(?:quota|quotas|usage|rate[\s-]?limits?|limits?|allowance|allowances|"
    r"credits?|cooldown|5h|5[\s-]?hour|five[\s-]?hour|weekly|"
    r"codex|chat\s*gpt|antigravity|gemini)\b",
    re.IGNORECASE,
)

_AUTO_RESET_DESCRIPTION_PATTERN = re.compile(
    r"\b(?:limits?|quotas?|usage|windows?|allowances?)\s+"
    r"(?:automatically\s+)?resets?\s+(?:every|each|daily|weekly|hourly|on\s+a\s+rolling)\b",
    re.IGNORECASE,
)

_RETWEET_PREFIX_PATTERN = re.compile(r"^RT\s+@[A-Za-z0-9_]+:", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class XPost:
    """Normalized post fetched from an X account timeline or feed."""

    id: str
    handle: str
    text: str
    url: str
    published_at: datetime | None = None
    is_retweet: bool = False
    is_reply_to_other: bool = False
    quoted_text: str | None = None
    quoted_handle: str | None = None


class XTimelineReader(Protocol):
    """Fetch recent public posts for a single normalized X handle."""

    async def fetch_posts(self, handle: str) -> tuple[XPost, ...]: ...


def normalize_x_handle(raw: str) -> str:
    """Strip whitespace and leading ``@`` and validate an X screen name."""
    cleaned = raw.strip().lstrip("@").strip()
    if not _HANDLE_PATTERN.fullmatch(cleaned):
        raise ValueError(f"Invalid X handle: {raw!r}")
    return cleaned


def parse_x_handles(raw: str) -> tuple[str, ...]:
    """Parse a comma-separated list of X handles, deduplicating case-insensitively."""
    handles: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        if not part.strip():
            continue
        handle = normalize_x_handle(part)
        key = handle.lower()
        if key not in seen:
            seen.add(key)
            handles.append(handle)
    return tuple(handles)


def clean_post_text(raw: str) -> str:
    """Strip HTML markup, decode entities, and collapse whitespace."""
    without_tags = _HTML_TAG_PATTERN.sub(" ", raw)
    unescaped = html.unescape(without_tags)
    return _WHITESPACE_PATTERN.sub(" ", unescaped).strip()


def status_url(handle: str, post_id: str) -> str:
    return f"https://x.com/{handle}/status/{post_id}"


def post_sort_key(post: XPost) -> tuple[int, int, str]:
    """Order posts oldest-first using timestamp, numeric tweet ID, then raw ID."""
    timestamp = int(post.published_at.timestamp()) if post.published_at else 0
    numeric_id = int(post.id) if post.id.isdigit() else 0
    return (timestamp, numeric_id, post.id)


def _text_announces_reset(raw_text: str) -> bool:
    text = clean_post_text(raw_text)
    if not text or _RETWEET_PREFIX_PATTERN.match(text):
        return False
    without_urls = _WHITESPACE_PATTERN.sub(" ", _URL_PATTERN.sub(" ", text)).strip()
    if not without_urls or _AUTO_RESET_DESCRIPTION_PATTERN.search(without_urls):
        return False

    non_question_clauses = [
        clause.strip()
        for clause in _SENTENCE_SPLIT_PATTERN.split(without_urls)
        if clause.strip() and not clause.strip().endswith("?")
    ]
    if not non_question_clauses:
        return False
    candidate = " ".join(non_question_clauses)

    cleaned = _NEGATED_RESET_PATTERN.sub(" ", candidate)
    cleaned = _EXCLUDED_RESET_PATTERN.sub(" ", cleaned)
    if _EXPLICIT_RESET_PHRASE_PATTERN.search(cleaned):
        return True
    return bool(
        _RESET_VERB_PATTERN.search(cleaned)
        and _QUOTA_CONTEXT_PATTERN.search(cleaned)
    )


def is_reset_announcement(
    post: XPost,
    *,
    monitored_handles: Collection[str] = (),
) -> bool:
    """Return True if ``post`` announces a quota, usage, or rate-limit reset."""
    if post.is_retweet or post.is_reply_to_other:
        return False
    outer_text = clean_post_text(post.text)
    if outer_text and _RETWEET_PREFIX_PATTERN.match(outer_text):
        return False
    if _text_announces_reset(post.text):
        return True
    if post.quoted_text:
        if post.quoted_handle and monitored_handles:
            monitored_lower = {
                handle.strip().lstrip("@").lower() for handle in monitored_handles
            }
            if post.quoted_handle.strip().lstrip("@").lower() in monitored_lower:
                return False
        outer_without_urls = _WHITESPACE_PATTERN.sub(
            " ", _URL_PATTERN.sub(" ", outer_text)
        ).strip()
        if outer_without_urls and _NEGATED_RESET_PATTERN.search(outer_without_urls):
            return False
        return _text_announces_reset(post.quoted_text)
    return False


def detect_products(post: XPost) -> tuple[str, ...]:
    """Infer affected products from post text, falling back to the account's focus."""
    combined = f"{post.text} {post.quoted_text or ''}"
    without_urls = _URL_PATTERN.sub(" ", combined)
    matched = tuple(
        name for name, pattern in _PRODUCT_PATTERNS if pattern.search(without_urls)
    )
    if matched:
        return matched
    fallback = _ACCOUNT_DEFAULT_PRODUCTS.get(post.handle.lower(), ())
    if fallback:
        return fallback
    if post.quoted_handle:
        return _ACCOUNT_DEFAULT_PRODUCTS.get(post.quoted_handle.lower(), ())
    return ()


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_created_at(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    try:
        return _ensure_utc(datetime.strptime(text, _TWITTER_CREATED_AT_FORMAT))
    except ValueError:
        pass
    try:
        normalized = text.replace("Z", "+00:00") if text.endswith("Z") else text
        return _ensure_utc(datetime.fromisoformat(normalized))
    except ValueError:
        pass
    try:
        return _ensure_utc(parsedate_to_datetime(text))
    except (TypeError, ValueError, IndexError):
        return None


def _finalize_posts(candidates: list[XPost]) -> tuple[XPost, ...]:
    """Deduplicate posts by ID and return them ordered oldest-first."""
    unique: list[XPost] = []
    seen_ids: set[str] = set()
    for post in candidates:
        if not post.id or post.id in seen_ids:
            continue
        seen_ids.add(post.id)
        unique.append(post)
    unique.sort(key=post_sort_key)
    return tuple(unique)


def _extract_syndication_tweet_text(tweet: Mapping[str, Any]) -> str:
    raw_text = (
        _nested_text(tweet, "note_tweet", "note_tweet_results", "result", "text")
        or _nested_text(tweet, "extended_tweet", "full_text")
        or tweet.get("full_text")
        or tweet.get("text")
        or ""
    )
    return clean_post_text(str(raw_text))


def _extract_handle_from_url_path(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    match = re.search(r"(?:^|/)([A-Za-z0-9_]{1,15})/status/\d+", value.strip())
    return match.group(1) if match else None


def _extract_syndication_quoted(
    tweet: Mapping[str, Any],
) -> tuple[str | None, str | None]:
    quoted = tweet.get("quoted_status")
    if not isinstance(quoted, Mapping):
        result = tweet.get("quoted_status_result")
        quoted = result.get("result") if isinstance(result, Mapping) else None
    if not isinstance(quoted, Mapping):
        return None, None
    quoted_text = _extract_syndication_tweet_text(quoted) or None
    if quoted_text is None:
        return None, None
    quoted_user = quoted.get("user")
    quoted_handle: str | None = None
    if isinstance(quoted_user, Mapping) and quoted_user.get("screen_name"):
        quoted_handle = str(quoted_user["screen_name"]).strip().lstrip("@") or None
    if quoted_handle is None:
        quoted_handle = _extract_handle_from_url_path(quoted.get("permalink"))
    if quoted_handle is None:
        quoted_permalink = tweet.get("quoted_status_permalink")
        if isinstance(quoted_permalink, Mapping):
            quoted_handle = _extract_handle_from_url_path(
                quoted_permalink.get("expanded")
            )
    return quoted_text, quoted_handle


def _extract_syndication_post(handle: str, entry: object) -> XPost | None:
    if not isinstance(entry, dict):
        return None
    content = entry.get("content")
    tweet = content.get("tweet") if isinstance(content, dict) else None
    if not isinstance(tweet, dict):
        return None

    post_id = str(tweet.get("id_str") or tweet.get("id") or "").strip()
    if not post_id:
        return None

    user = tweet.get("user")
    author_handle = (
        str(user.get("screen_name")).strip()
        if isinstance(user, dict) and user.get("screen_name")
        else handle
    )
    # Timeline entries authored by someone else are retweets.
    is_retweet = (
        bool(tweet.get("retweeted_status"))
        or bool(tweet.get("retweeted_status_result"))
        or author_handle.lower() != handle.lower()
    )
    reply_to = tweet.get("in_reply_to_screen_name")
    is_reply_to_other = (
        isinstance(reply_to, str)
        and bool(reply_to.strip())
        and reply_to.strip().lower() != handle.lower()
    )
    quoted_text, quoted_handle = _extract_syndication_quoted(tweet)
    return XPost(
        id=post_id,
        handle=handle,
        text=_extract_syndication_tweet_text(tweet),
        url=status_url(handle, post_id),
        published_at=_parse_created_at(tweet.get("created_at")),
        is_retweet=is_retweet,
        is_reply_to_other=is_reply_to_other,
        quoted_text=quoted_text,
        quoted_handle=quoted_handle,
    )


def parse_syndication_html(handle: str, body: str) -> tuple[XPost, ...]:
    """Extract normalized posts from an X syndication profile timeline HTML page."""
    match = _NEXT_DATA_PATTERN.search(body)
    if not match:
        raise XFeedError(
            f"Syndication response for @{handle} does not contain __NEXT_DATA__ JSON."
        )
    try:
        payload = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise XFeedError(
            f"Invalid __NEXT_DATA__ JSON for @{handle}: {exc}"
        ) from exc

    if not isinstance(payload, Mapping):
        raise XFeedError(
            f"Syndication response for @{handle} is not a JSON object."
        )
    props = payload.get("props")
    page_props = props.get("pageProps") if isinstance(props, Mapping) else None
    timeline = page_props.get("timeline") if isinstance(page_props, Mapping) else None
    entries = timeline.get("entries") if isinstance(timeline, Mapping) else None
    if not isinstance(entries, list):
        raise XFeedError(
            f"Syndication response for @{handle} does not contain timeline entries."
        )

    posts = [
        post
        for entry in entries
        if (post := _extract_syndication_post(handle, entry)) is not None
    ]
    return _finalize_posts(posts)


def _extract_api_post(
    handle: str,
    item: object,
    *,
    included_tweets: Mapping[str, Mapping[str, Any]] | None = None,
    included_users: Mapping[str, str] | None = None,
) -> XPost | None:
    if not isinstance(item, dict):
        return None
    post_id = str(item.get("id") or "").strip()
    if not post_id:
        return None

    referenced = item.get("referenced_tweets")
    is_retweet = False
    is_reply_to_other = False
    quoted_id: str | None = None
    if isinstance(referenced, list):
        author_id = item.get("author_id")
        reply_user_id = item.get("in_reply_to_user_id")
        for ref in referenced:
            if not isinstance(ref, dict):
                continue
            ref_type = ref.get("type")
            if ref_type == "retweeted":
                is_retweet = True
            elif (
                ref_type == "replied_to"
                and author_id
                and reply_user_id
                and author_id != reply_user_id
            ):
                is_reply_to_other = True
            elif ref_type == "quoted" and ref.get("id") and quoted_id is None:
                quoted_id = str(ref["id"]).strip() or None

    quoted_text: str | None = None
    quoted_handle: str | None = None
    if quoted_id and included_tweets and quoted_id in included_tweets:
        quoted_item = included_tweets[quoted_id]
        raw_quoted = (
            _nested_text(quoted_item, "note_tweet", "text")
            or quoted_item.get("text")
            or ""
        )
        quoted_text = clean_post_text(str(raw_quoted)) or None
        quoted_author_id = str(quoted_item.get("author_id") or "").strip()
        if quoted_text and quoted_author_id and included_users:
            quoted_handle = included_users.get(quoted_author_id)

    raw_text = _nested_text(item, "note_tweet", "text") or item.get("text") or ""
    return XPost(
        id=post_id,
        handle=handle,
        text=clean_post_text(str(raw_text)),
        url=status_url(handle, post_id),
        published_at=_parse_created_at(item.get("created_at")),
        is_retweet=is_retweet,
        is_reply_to_other=is_reply_to_other,
        quoted_text=quoted_text,
        quoted_handle=quoted_handle,
    )


def parse_x_api_tweets_json(handle: str, payload: Mapping[str, Any]) -> tuple[XPost, ...]:
    """Extract normalized posts from an X API v2 ``/2/users/:id/tweets`` response."""
    data = payload.get("data")
    if not isinstance(data, list):
        meta = payload.get("meta")
        if isinstance(meta, Mapping) and meta.get("result_count") == 0:
            return ()
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            first = errors[0] if isinstance(errors[0], Mapping) else {}
            detail = first.get("detail") or first.get("title") or "Unknown API error"
            raise XFeedError(f"X API error for @{handle}: {detail}")
        return ()

    includes = payload.get("includes")
    included_tweets: dict[str, Mapping[str, Any]] = {}
    included_users: dict[str, str] = {}
    if isinstance(includes, Mapping):
        raw_tweets = includes.get("tweets")
        if isinstance(raw_tweets, list):
            for entry in raw_tweets:
                if isinstance(entry, Mapping) and entry.get("id"):
                    included_tweets[str(entry["id"]).strip()] = entry
        raw_users = includes.get("users")
        if isinstance(raw_users, list):
            for entry in raw_users:
                if (
                    isinstance(entry, Mapping)
                    and entry.get("id")
                    and entry.get("username")
                ):
                    username = str(entry["username"]).strip().lstrip("@")
                    if username:
                        included_users[str(entry["id"]).strip()] = username

    posts = [
        post
        for item in data
        if (
            post := _extract_api_post(
                handle,
                item,
                included_tweets=included_tweets,
                included_users=included_users,
            )
        )
        is not None
    ]
    return _finalize_posts(posts)


def _nested_text(mapping: Mapping[str, Any], *keys: str) -> str:
    current: Any = mapping
    for key in keys:
        if not isinstance(current, Mapping):
            return ""
        current = current.get(key)
    return current if isinstance(current, str) else ""


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _entry_link(element: ET.Element) -> str:
    fallback = ""
    for child in element:
        if _local_tag(child.tag) != "link":
            continue
        if child.text and child.text.strip():
            return child.text.strip()
        href = (child.attrib.get("href") or "").strip()
        if not href:
            continue
        rel = (child.attrib.get("rel") or "").strip().lower()
        if rel in {"", "alternate"}:
            return href
        if not fallback and rel not in {"enclosure", "self", "via"}:
            fallback = href
    return fallback


def _child_text(element: ET.Element, *names: str) -> str:
    for name in names:
        for child in element:
            if _local_tag(child.tag) != name:
                continue
            if child.text and child.text.strip():
                return child.text.strip()
            href = child.attrib.get("href")
            if href and href.strip():
                return href.strip()
    return ""


def _extract_post_id(raw_id: str, url: str) -> str:
    for candidate in (url, raw_id):
        match = _STATUS_ID_FROM_URL_PATTERN.search(candidate)
        if match:
            return match.group(1)
    return raw_id.strip()


def _extract_rss_quote(raw_html: str) -> tuple[str, str | None, str | None]:
    """Split an RSS/Atom HTML body into outer HTML, quoted text, and optional handle."""
    match = _RSS_QUOTE_BLOCK_PATTERN.search(raw_html)
    if match is None:
        return raw_html, None, None

    inner_html = match.group(1) if match.group(1) is not None else (match.group(2) or "")
    outer_html = _RSS_QUOTE_BLOCK_PATTERN.sub(" ", raw_html)
    quoted_text = clean_post_text(inner_html) or None

    quoted_handle = _extract_handle_from_url_path(inner_html)
    if quoted_handle is None and quoted_text:
        mention = _QUOTED_HANDLE_MENTION_PATTERN.search(quoted_text)
        if mention:
            candidate = mention.group(1) or mention.group(2)
            if candidate:
                quoted_handle = candidate

    return outer_html, quoted_text, quoted_handle


def parse_rss_or_atom(handle: str, body: str) -> tuple[XPost, ...]:
    """Extract normalized posts from an RSS 2.0 or Atom XML feed."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError as exc:
        raise XFeedError(f"Invalid RSS/Atom XML for @{handle}: {exc}") from exc

    root_tag = _local_tag(root.tag).lower()
    if root_tag not in {"rss", "feed", "rdf"}:
        raise XFeedError(
            f"Unexpected root element <{root_tag}> in RSS/Atom feed for @{handle}."
        )

    items = [
        element
        for element in root.iter()
        if _local_tag(element.tag) in {"item", "entry"}
    ]
    posts: list[XPost] = []
    for item in items:
        link = _entry_link(item)
        guid = _child_text(item, "guid", "id")
        post_id = _extract_post_id(guid, link)
        if not post_id:
            continue

        raw_text = _child_text(item, "description", "content", "summary", "title")
        outer_html, quoted_text, quoted_handle = _extract_rss_quote(raw_text)
        text = clean_post_text(outer_html)
        title = clean_post_text(_child_text(item, "title"))
        is_retweet = bool(
            _RETWEET_PREFIX_PATTERN.match(title)
            or _RETWEET_PREFIX_PATTERN.match(text)
            or title.lower().startswith("rt by ")
        )
        published_at = _parse_created_at(
            _child_text(item, "pubDate", "published", "updated")
        )
        url = (
            status_url(handle, post_id)
            if post_id.isdigit()
            else (link or status_url(handle, post_id))
        )
        posts.append(
            XPost(
                id=post_id,
                handle=handle,
                text=text,
                url=url,
                published_at=published_at,
                is_retweet=is_retweet,
                quoted_text=quoted_text,
                quoted_handle=quoted_handle,
            )
        )
    return _finalize_posts(posts)


def parse_retry_after(raw: str | None) -> float | None:
    """Parse an HTTP Retry-After header (seconds or HTTP-date) clamped safely."""
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    if text.isdigit():
        return max(0.0, min(MAX_RETRY_AFTER_SECONDS, float(text)))
    try:
        target = _ensure_utc(parsedate_to_datetime(text))
        delay = (target - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, min(MAX_RETRY_AFTER_SECONDS, delay))
    except (TypeError, ValueError, IndexError):
        return None


def _build_syndication_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.set_ciphers(X_SYNDICATION_CIPHERS)
    return context


def _http_get_text(
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    timeout: float = X_HTTP_TIMEOUT_SECONDS,
    label: str = "X",
    max_bytes: int = MAX_RESPONSE_BYTES,
    ssl_context: ssl.SSLContext | None = None,
) -> str:
    request_headers = {"User-Agent": X_USER_AGENT, **(headers or {})}
    request = urllib.request.Request(url, headers=request_headers, method="GET")
    try:
        with urllib.request.urlopen(
            request, timeout=timeout, context=ssl_context
        ) as response:
            data = response.read(max_bytes + 1)
            if len(data) > max_bytes:
                raise XFeedError(
                    f"{label} response exceeds the {max_bytes}-byte limit."
                )
            return data.decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        retry_after_seconds: float | None = None
        detail = f"HTTP {exc.code} ({exc.reason})"
        if exc.code == 429:
            retry_after_raw = exc.headers.get("Retry-After") if exc.headers else None
            retry_after_seconds = parse_retry_after(retry_after_raw)
            if retry_after_raw:
                detail = f"{detail}, Retry-After={retry_after_raw}"
        raise XFeedError(
            f"{label} fetch failed: {detail}",
            status_code=exc.code,
            retry_after_seconds=retry_after_seconds,
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise XFeedError(f"{label} connection error: {exc}") from exc


async def _fetch_template_text(
    url_template: str,
    handle: str,
    *,
    headers: Mapping[str, str],
    timeout: float,
    label_prefix: str,
    ssl_context: ssl.SSLContext | None = None,
) -> tuple[str, str]:
    normalized = normalize_x_handle(handle)
    url = url_template.format(handle=urllib.parse.quote(normalized))
    body = await asyncio.to_thread(
        _http_get_text,
        url,
        headers=headers,
        timeout=timeout,
        label=f"{label_prefix} @{normalized}",
        ssl_context=ssl_context,
    )
    return normalized, body


class SyndicationXTimelineReader:
    """Fetch public X timelines via the anonymous syndication embed endpoint."""

    def __init__(
        self,
        *,
        url_template: str = X_SYNDICATION_URL_TEMPLATE,
        timeout: float = X_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._url_template = url_template
        self._timeout = timeout
        self._ssl_context = _build_syndication_ssl_context()

    async def fetch_posts(self, handle: str) -> tuple[XPost, ...]:
        normalized, body = await _fetch_template_text(
            self._url_template,
            handle,
            headers={
                "User-Agent": X_SYNDICATION_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml",
                "Accept-Language": "en-US,en;q=0.9",
            },
            timeout=self._timeout,
            label_prefix="X-Syndication",
            ssl_context=self._ssl_context,
        )
        return parse_syndication_html(normalized, body)


class RssXTimelineReader:
    """Fetch X timelines via a user-configured RSS/Atom bridge URL template."""

    def __init__(
        self,
        url_template: str,
        *,
        timeout: float = X_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        if "{handle}" not in url_template:
            raise ValueError("RSS URL template must contain '{handle}'.")
        self._url_template = url_template
        self._timeout = timeout

    async def fetch_posts(self, handle: str) -> tuple[XPost, ...]:
        normalized, body = await _fetch_template_text(
            self._url_template,
            handle,
            headers={
                "Accept": (
                    "application/rss+xml,application/atom+xml,"
                    "application/xml,text/xml"
                )
            },
            timeout=self._timeout,
            label_prefix="X-RSS",
        )
        return parse_rss_or_atom(normalized, body)


class XApiV2TimelineReader:
    """Fetch X timelines via the official X API v2 using a bearer token."""

    def __init__(
        self,
        bearer_token: str,
        *,
        base_url: str = X_API_BASE_URL,
        max_results: int = 10,
        timeout: float = X_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        token = bearer_token.strip()
        if not token:
            raise ValueError("X_API_BEARER_TOKEN must not be empty.")
        self._bearer_token = token
        self._base_url = base_url.rstrip("/")
        self._max_results = max(5, min(100, max_results))
        self._timeout = timeout
        self._user_ids: dict[str, str] = {}

    def _auth_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._bearer_token}",
            "Accept": "application/json",
        }

    async def _fetch_json(self, url: str, handle: str) -> dict[str, Any]:
        raw = await asyncio.to_thread(
            _http_get_text,
            url,
            headers=self._auth_headers(),
            timeout=self._timeout,
            label=f"X-API @{handle}",
        )
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise XFeedError(f"Invalid X API JSON for @{handle}: {exc}") from exc
        if not isinstance(payload, dict):
            raise XFeedError(f"Unexpected X API response for @{handle}.")
        return payload

    async def _resolve_user_id(self, handle: str) -> str:
        cache_key = handle.lower()
        cached = self._user_ids.get(cache_key)
        if cached:
            return cached
        url = f"{self._base_url}/users/by/username/{urllib.parse.quote(handle)}"
        payload = await self._fetch_json(url, handle)
        data = payload.get("data")
        user_id = str(data.get("id") or "").strip() if isinstance(data, Mapping) else ""
        if not user_id:
            raise XFeedError(f"X API did not return a user ID for @{handle}.")
        self._user_ids[cache_key] = user_id
        return user_id

    async def fetch_posts(self, handle: str) -> tuple[XPost, ...]:
        normalized = normalize_x_handle(handle)
        user_id = await self._resolve_user_id(normalized)
        query = urllib.parse.urlencode(
            {
                "max_results": self._max_results,
                "exclude": "retweets",
                "expansions": "referenced_tweets.id,referenced_tweets.id.author_id",
                "user.fields": "username",
                "tweet.fields": (
                    "created_at,text,note_tweet,author_id,"
                    "in_reply_to_user_id,referenced_tweets"
                ),
            }
        )
        url = f"{self._base_url}/users/{urllib.parse.quote(user_id)}/tweets?{query}"
        payload = await self._fetch_json(url, normalized)
        return parse_x_api_tweets_json(normalized, payload)
