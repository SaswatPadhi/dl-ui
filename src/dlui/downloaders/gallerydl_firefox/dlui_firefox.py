"""Has gallery-dl ask as Firefox does (``look.Firefox``): loaded by it as a folder of extractors is
(``-X``), of which there's none here. Its own connections, Python's, say what it is, whatever name
it gives; these are curl_cffi's, all of Firefox's by what's in their environment (scripts/firefox).
It runs in gallery-dl's process, and imports nothing of dl-ui's."""

from __future__ import annotations

import http.client
import re
import sys
from typing import Any

import requests
from curl_cffi import requests as curl
from gallery_dl.extractor import common
from requests.structures import CaseInsensitiveDict


class _Body:
    """An answer's body, as requests reads one."""

    chunked = False  # (gallery-dl asks)

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.chunks, self.left = answer.iter_content(), b""
        said = http.client.HTTPMessage()  # (where requests looks for the cookies it sets)
        for name, value in answer.headers.multi_items():
            said[name] = value
        self._original_response = type("Said", (), {"msg": said, "isclosed": lambda self: True})()

    def stream(self, size: int, decode_content: bool | None = None) -> Any:
        while data := self.read(size):
            yield data

    def read(self, size: int | None = -1, decode_content: bool | None = None) -> bytes:
        try:
            while size is None or size < 0 or len(self.left) < size:
                self.left += next(self.chunks)
        except StopIteration:
            pass
        except curl.exceptions.RequestException as exc:
            raise requests.exceptions.ChunkedEncodingError(exc) from exc
        size = len(self.left) if size is None or size < 0 else size
        data, self.left = self.left[:size], self.left[size:]
        return data

    def words(self) -> str:
        """Its first words, a page's as it shows them: they're there to be read after, too."""
        start = self.read(16384)
        self.left = start + self.left
        page = re.sub(rb"(?is)<(script|style)\b.*?(?:</\1>|$)|<[^>]*>", b" ", start)
        return " ".join(page.decode("utf-8", "replace").split())[:200]

    def close(self) -> None:
        self.answer.close()

    release_conn = close


class _Firefox(requests.adapters.BaseAdapter):
    def __init__(self) -> None:
        super().__init__()
        # (its cookies are gallery-dl's to keep, and to send: else each would be sent twice)
        self.session = curl.Session(impersonate="firefox", trust_env=False, discard_cookies=True)

    def send(
        self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None
    ) -> requests.Response:
        # (its languages are its own; a body's length is curl's to say)
        ours = ("accept-language", "content-length")
        headers = {name: v for name, v in request.headers.items() if name.lower() not in ours}
        # gallery-dl takes anything (*/*), whether it opens a page or asks as one's script would
        if headers.get("Accept") == "*/*" and headers.get("Sec-Fetch-Mode") != "cors":
            del headers["Accept"]
        try:
            answer = self.session.request(
                request.method,
                request.url,
                headers=headers,
                data=request.body,
                timeout=timeout,
                verify=verify,
                proxies=proxies,
                allow_redirects=False,
                stream=True,
            )
        except curl.exceptions.Timeout as exc:
            raise requests.exceptions.ConnectTimeout(exc, request=request) from exc
        except curl.exceptions.RequestException as exc:
            raise requests.exceptions.ConnectionError(exc, request=request) from exc
        response = requests.Response()
        response.status_code, response.reason = answer.status_code, answer.reason
        response.headers = CaseInsensitiveDict(answer.headers)
        response.encoding = requests.utils.get_encoding_from_headers(response.headers)
        response.url, response.request, response.connection = request.url, request, self
        response.raw = _Body(answer)
        if answer.status_code in (403, 429, 503):  # (scripts/firefox says that, and where: why?)
            who, why = answer.headers.get("server"), response.raw.words()
            print(f"[dl-ui] response ({who}): {why}", file=sys.stderr, flush=True)
        requests.cookies.extract_cookies_to_jar(response.cookies, request, response.raw)
        return response

    def close(self) -> None:
        self.session.close()


common._build_requests_adapter = lambda *ways: _Firefox()
