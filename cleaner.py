# =============================================================
# Phase 2 - Task 4: Footer, Unsubscribe and Thread Cleaner
# Removes email noise before JD hash creation
# =============================================================

import re
from html.parser import HTMLParser


class HTMLToTextParser(HTMLParser):
    """Simple HTML to plain text converter."""

    # Tags whose START should force a real line break — paragraph/row/list
    # level structure. NOTE: td/th are deliberately NOT here — two cells in
    # the same row (e.g. "Role:" | "Java Developer") usually belong on one
    # logical line, so they get a space (below), not a hard newline.
    _BLOCK_TAGS = {
        "br", "p", "div", "li", "tr", "table", "ul", "ol",
        "h1", "h2", "h3", "h4", "h5", "h6",
    }

    # Tags that can only be visible content, never part of a real <head>.
    # Office markup (<xml>, <o:...>, <w:...>) is deliberately NOT here: Outlook
    # puts it inside <head>.
    _CONTENT_TAGS = _BLOCK_TAGS | {
        "td", "th", "tbody", "thead", "tfoot", "span", "font", "b", "strong",
        "i", "em", "u", "a", "img", "center", "blockquote", "pre", "hr",
        "section", "article", "main", "header", "footer", "dl", "dt", "dd",
    }

    # BUG FIX ("HTML email loses its whole body, marked not a requirement"):
    # one shared on/off flag used to cover <head>, <style> and <script>, so
    #   - a missing </head> (browsers accept it) skipped everything up to the
    #     end of the email, leaving an empty body;
    #   - </style> inside <head> switched skipping off too early, and a <title>
    #     after it leaked in as the first line of the body ("Weekly Newsletter"
    #     then got a genuine posting rejected).
    # Each is now tracked on its own:
    #   - the head ends at </head> or <body>, and a <title> in it is skipped;
    #   - text after a </style> or </script> in the head is kept, because broken
    #     templates put the real message there;
    #   - otherwise text from the first content tag onwards is kept as well, but
    #     dropped again if </head> turns up later: only a head that is never
    #     closed needs it.
    def __init__(self):
        super().__init__()
        self.text_parts = []
        self._in_raw = False        # inside <style>/<script>
        self._in_head = False
        self._in_title = False      # inside a <title> that is inside <head>
        self._head_resumed = False  # a </style>/</script> was seen in this <head>
        # text_parts range to drop again if this <head> turns out to be closed
        self._head_text_at = None
        self._head_text_end = None

    def _is_skipping(self):
        return (
            self._in_raw
            or self._in_title
            or (
                self._in_head
                and not self._head_resumed
                and self._head_text_at is None
            )
        )

    def _leave_head(self):
        self._in_head = False
        self._in_title = False
        self._head_resumed = False
        self._head_text_at = None
        self._head_text_end = None

    def _last_char(self):
        for part in reversed(self.text_parts):
            if part:
                return part[-1]
        return ""

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._in_raw = True
            return
        if tag == "head":
            self._leave_head()
            self._in_head = True
            return
        if tag == "body":
            self._leave_head()
        elif self._in_head:
            if tag == "title":
                self._in_title = True
            elif tag in self._CONTENT_TAGS:
                if tag in self._BLOCK_TAGS:
                    self._in_title = False
                if not self._head_resumed and self._head_text_at is None:
                    self._head_text_at = len(self.text_parts)
        if tag in self._BLOCK_TAGS:
            self.text_parts.append("\n")
        elif self._last_char() not in ("", "\n", " ", "\t"):
            # BUG FIX: previously ONLY br/p/div/li/tr inserted any separator.
            # Real recruiter HTML (Outlook/Word-pasted tables, <span>-only
            # markup) puts each field in its own <td>/<span> with zero
            # whitespace between tags in the source, e.g.
            #   ...Trintech</td><td>Location: Drive, Plano...
            # With no separator inserted here, that becomes the literal
            # string "TrintechLocation: Drive, Plano..." — which is exactly
            # the "TrintechLocation:" garbage seen in the Requirements table.
            # A plain space (not a newline) is enough to stop labels/values
            # fusing into one token, without breaking same-row "Label: Value"
            # pairs onto separate lines.
            self.text_parts.append(" ")

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in ("script", "style"):
            self._in_raw = False
            if self._in_head and not self._head_resumed:
                self._head_resumed = True
                self._head_text_end = len(self.text_parts)
        elif tag == "title":
            self._in_title = False
        elif tag == "head":
            if self._head_text_at is not None:
                # The head was closed after all: drop that text, keep only its
                # line breaks/spaces.
                start, end = self._head_text_at, self._head_text_end
                if end is None:
                    end = len(self.text_parts)
                self.text_parts[start:end] = [
                    part for part in self.text_parts[start:end]
                    if part in ("\n", " ")
                ]
            self._leave_head()

    def handle_data(self, data):
        if not self._is_skipping():
            self.text_parts.append(data)

    def get_text(self):
        return "".join(self.text_parts)


def html_to_text(html: str) -> str:
    """Convert HTML to plain text."""
    if not html:
        return ""
    try:
        parser = HTMLToTextParser()
        parser.feed(html)
        # Without close(), text after the last tag is lost when it ends close
        # to an "&" ("Skills: R&D").
        parser.close()
        return parser.get_text()
    except Exception:
        # Fallback: strip all HTML tags with regex
        return re.sub(r'<[^>]+>', ' ', html)