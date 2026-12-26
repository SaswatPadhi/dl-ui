"""The tests' file server's gallery, for gallery-dl (its generic extractor knows no ports). It has
a smaller picture of each file, at a link like the file's."""

import re
from urllib.parse import urljoin

from gallery_dl.extractor.common import Extractor, Message
from gallery_dl.text import nameext_from_url


class StandGalleryExtractor(Extractor):
    category = "stand"
    subcategory = "gallery"
    pattern = r"https?://([\w.]+):\d+/gallery\.html"
    directory_fmt = ("{category}", "{site}")
    filename_fmt = "{num} {filename}.{extension}"
    archive_fmt = "{num}"

    def items(self):
        site = self.groups[0]
        page = self.request(self.url)  # (it may be elsewhere now: by https://, say)
        yield Message.Directory, "", {"site": site}
        for num, path in enumerate(re.findall(r'src="([^"]+)"', page.text), 1):
            link = urljoin(page.url, path)
            small = re.sub(r"/(?:pics|videos)/[^?]*", f"/pics/lime/small{num}.png", link)
            more = {"num": num, "site": site, "thumbnail": small}
            yield Message.Url, link, nameext_from_url(link, more)
