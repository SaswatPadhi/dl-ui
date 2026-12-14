"""Fixes to yt-dlp's extractors that dl-ui carries until yt-dlp has them: a yt-dlp plugin, which
every run of yt-dlp's loads (``--plugin-dirs``). Each overrides the extractor it fixes
(``plugin_name``) and leaves it as it is where yt-dlp's own works, so that one can stay a while
after yt-dlp has its fix; take it out then."""

import html
import re
from urllib.parse import urljoin

from yt_dlp.extractor.xhamster import XHamsterUserIE
from yt_dlp.utils import extract_attributes

# The link to a profile's next page, as xHamster has it now:
# <a class="prev-next-list-link prev-next-list-link--next" href="…" rel="next">Next</a>
_NEXT = re.compile(r"""<a\b[^>]*\brel=(["'])(?:[^"'>]*\s)?next(?:\s[^"'>]*)?\1[^>]*>""", re.I)
# The one yt-dlp follows
_FOLLOWED = re.compile(r"""<a[^>]+data-page=["']next[^>]+>""")


class _XHamsterUserPagesIE(XHamsterUserIE, plugin_name="dlui"):
    """A profile's videos past its first page (46): yt-dlp follows the link marked
    data-page="next", which xHamster's pages mark rel="next" now (yt-dlp#16727, not merged as
    of December 2026). Each page gets one marked as yt-dlp looks for, first, to the page its
    own link is to; not to a page fetched already, so that it can't go round and round."""

    def _real_extract(self, url):
        self._dlui_pages = set()
        return super()._real_extract(url)

    def _download_webpage(self, url_or_request, *args, **kwargs):
        page = super()._download_webpage(url_or_request, *args, **kwargs)
        url = getattr(url_or_request, "url", url_or_request)
        pages = self.__dict__.setdefault("_dlui_pages", set())
        pages.add(url)
        if not isinstance(page, str) or _FOLLOWED.search(page):
            return page  # (as yt-dlp knows them, or once it does)
        found = _NEXT.search(page)
        href = found and extract_attributes(found.group(0)).get("href")
        if not href or (href := urljoin(url, href)) in pages:
            return page
        return f'<a data-page="next" href="{html.escape(href)}"></a>{page}'
