"""Fetch and extract the website context used to plan media."""

import hashlib
import time
from datetime import timedelta
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser

import httpx

from .db import now
from .monitoring import event


class WebsiteText(HTMLParser):
    """Visible homepage text in page order, plus meta descriptions and image descriptions."""

    SKIP = {"script", "style", "noscript", "svg", "template"}
    META = {"description", "og:description", "twitter:description", "keywords"}

    def __init__(self):
        super().__init__()
        self.lines, self.images, self.meta, self.skip = [], [], [], 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in self.SKIP:
            self.skip += 1
        if tag == "meta" and (attrs.get("name") or attrs.get("property")) in self.META:
            self.meta.append(attrs.get("content") or "")
        if tag == "img" and (attrs.get("alt") or "").strip():
            self.images.append(" ".join(attrs["alt"].split()))

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip:
            self.skip -= 1

    def handle_data(self, data):
        text = " ".join(data.split())
        # Page order is kept so labels such as "Coming soon" stay beside their system.
        if not self.skip and text and (not self.lines or self.lines[-1] != text):
            self.lines.append(text)


class WebsiteContextError(ValueError):
    def __init__(self, reason, *, retryable=False, retry_after=0):
        self.retryable, self.retry_after = retryable, retry_after
        super().__init__(
            f"Could not read tudelu.com brand context: {reason}. Retry later or turn off website inspiration."
        )


def website_retry_after(response):
    """Honor a site's Retry-After without retaining response headers or URLs in errors."""
    value = response.headers.get("retry-after", "")
    try:
        delay = int(value) if value.isdigit() else parsedate_to_datetime(value).timestamp() - time.time()
        now() + timedelta(seconds=delay)  # Reject delays outside the supported timestamp range.
        return max(0, delay)
    except (ValueError, TypeError, OverflowError):
        return 0


def _website_snapshot():
    # Fixed company origin; no arbitrary URLs, scripts, or instructions are executed.
    with httpx.Client(timeout=httpx.Timeout(15, connect=5), follow_redirects=False) as client:
        with client.stream("GET", "https://tudelu.com/") as response:
            response.raise_for_status()
            content = bytearray()
            for part in response.iter_bytes(chunk_size=65536):
                if len(content) + len(part) > 2_000_000:
                    raise WebsiteContextError("the website response exceeded the 2 MB limit")
                content.extend(part)
    parser = WebsiteText()
    parser.feed(content.decode("utf-8", errors="replace"))
    text = " | ".join([m for m in parser.meta if m.strip()] + parser.lines)[:6000]
    if not text:
        raise WebsiteContextError("the page contained no readable brand context")
    return {
        "url": "https://tudelu.com/",
        "text": text,
        "image_descriptions": list(dict.fromkeys(parser.images))[:30],
        "sha256": hashlib.sha256(content).hexdigest(),
        "fetched_at": now().isoformat(),
    }


def website_snapshot(settings):
    if settings.ai_mode == "fixture":
        return {
            "url": "https://tudelu.com/",
            "text": "Offline architectural design fixture",
            "image_descriptions": [],
            "demo_only": True,
        }
    for attempt in range(2):
        status = None
        try:
            return _website_snapshot()
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            error = WebsiteContextError(
                f"the website returned HTTP {status}", retryable=status in {408, 429} or status >= 500,
                retry_after=max(300 if status == 429 else 0, website_retry_after(exc.response)),
            )
        except httpx.TimeoutException:
            error = WebsiteContextError("the website request timed out", retryable=True)
        except httpx.HTTPError:
            error = WebsiteContextError("the website connection failed", retryable=True)
        except WebsiteContextError as exc:
            error = exc
        event("website_context_failed", attempt=attempt + 1, status=status, retryable=error.retryable,
              reason=str(error))
        if not error.retryable or error.retry_after or attempt == 1:
            raise error from None
        time.sleep(1)
