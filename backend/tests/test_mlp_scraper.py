"""
MyLinkPaste codes (mlp://<24 hex>): a channel tree read from DNS TXT records
through DNS-over-HTTPS and imported as an M3U list.
"""
import asyncio
import base64
import gzip
import json

import pytest

from app.models.url_types import MlpURL, create_url_object
from app.scrapers import create_scraper_for_url
from app.scrapers.mlp import MlpScraper, decode_payload, join_txt_answer

ROOT = 'a' * 24
BRANCH = 'b' * 24
DEAD = 'c' * 24
ID1 = '1' * 40
ID2 = '2' * 40
ID3 = '3' * 40


def b64(tree, gz=False):
    raw = json.dumps(tree).encode()
    if gz:
        raw = gzip.compress(raw)
    return base64.b64encode(raw).decode().rstrip('=')


TREES = {
    ROOT: [
        {'name': 'Sports', 'type': 'category', 'ref': BRANCH},
        {'name': 'Gone', 'type': 'category', 'ref': DEAD},
        {'name': 'Loop', 'type': 'category', 'ref': ROOT},
        {'name': 'News One', 'url': f'acestream://{ID3.upper()}'},
        {'name': 'Web only', 'url': 'https://example.test/page'},
    ],
    BRANCH: [
        {'name': 'Sports One', 'url': f'acestream://{ID1}',
         'subLinks': [{'name': 'Sports One B', 'url': f'acestream://{ID2}'}]},
        {'name': 'Sports One again', 'url': f'acestream://{ID1}'},
    ],
}


class FakeMlpScraper(MlpScraper):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.asked = []

    async def _txt(self, name):
        code = name.split('.')[0]
        self.asked.append(code)
        if code not in TREES:
            raise RuntimeError('NXDOMAIN')
        return b64(TREES[code], gz=(code == BRANCH))


class TestMlpURL:
    @pytest.mark.parametrize('url_type', ['auto', 'regular', 'mlp'])
    def test_code_is_its_own_type(self, url_type):
        url = f'mlp://{ROOT.upper()}/'
        obj = create_url_object(url, url_type)
        assert isinstance(obj, MlpURL)
        assert obj.get_normalized_url() == f'mlp://{ROOT}'
        assert isinstance(create_scraper_for_url(url, url_type), MlpScraper)

    @pytest.mark.parametrize('url', ['mlp://short', f'mlp://{"z" * 24}', 'mlp://'])
    def test_malformed_code_rejected(self, url):
        with pytest.raises(ValueError):
            create_url_object(url, 'auto')


class TestPayload:
    def test_plain_and_gzipped(self):
        assert decode_payload(b64([{'a': 1}])) == [{'a': 1}]
        assert decode_payload(b64([{'a': 1}], gz=True)) == [{'a': 1}]
        assert decode_payload('') is None
        assert decode_payload('!!notbase64') is None

    def test_split_txt_strings_are_joined(self):
        answer = {'Answer': [{'data': '"abc" "def"'}, {'data': 'ghi'}]}
        assert join_txt_answer(answer) == 'abcdefghi'
        assert join_txt_answer({}) == ''


class TestScrape:
    def test_tree_becomes_m3u_with_top_group(self):
        scraper = FakeMlpScraper(MlpURL(f'mlp://{ROOT}'))
        content = asyncio.run(scraper.fetch_content(f'mlp://{ROOT}'))
        lines = content.splitlines()
        assert lines[0] == '#EXTM3U'
        assert lines[1:] == [
            '#EXTINF:-1 group-title="Sports",Sports One',
            f'acestream://{ID1}',
            '#EXTINF:-1 group-title="Sports",Sports One B',
            f'acestream://{ID2}',
            '#EXTINF:-1 group-title="News One",News One',
            f'acestream://{ID3}',
        ]
        # The loop back to the root is not followed twice; the dead branch is skipped.
        assert scraper.asked.count(ROOT) == 1
        assert DEAD in scraper.asked

    def test_missing_root_is_an_error(self):
        scraper = FakeMlpScraper(MlpURL(f'mlp://{DEAD}'))
        with pytest.raises(RuntimeError):
            asyncio.run(scraper.fetch_content(f'mlp://{DEAD}'))
