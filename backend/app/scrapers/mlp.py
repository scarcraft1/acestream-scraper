"""
MyLinkPaste scraper.

A MyLinkPaste code names a channel tree that travels inside DNS: the TXT
record of ``<code>.elcano.top`` holds base64 (sometimes gzipped) JSON. Each
entry is either a category pointing at another code, or a stream whose url is
``acestream://<id>``; some entries also carry ``subLinks``. The tree is read
through DNS-over-HTTPS and handed to the normal import as an M3U list, with
the top category as the group.
"""
import base64
import gzip
import json
import logging
import re
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

from app.models.url_types import MlpURL
from app.scrapers.http import HTTPScraper

logger = logging.getLogger(__name__)

DOMAIN = 'elcano.top'
DOH_ENDPOINTS = ('https://dns.google/resolve', 'https://cloudflare-dns.com/dns-query')
MAX_DEPTH = 6
MAX_CODES = 200
ACESTREAM_URL = re.compile(r'acestream://([0-9a-fA-F]{40})')


def decode_payload(text: str) -> Optional[Any]:
    """base64 (optionally gzip) JSON; None when the record is not a tree."""
    if not text:
        return None
    try:
        raw = base64.b64decode(text + '=' * (-len(text) % 4))
    except (ValueError, TypeError):
        return None
    if raw[:2] == b'\x1f\x8b':
        try:
            raw = gzip.decompress(raw)
        except OSError:
            return None
    try:
        return json.loads(raw.decode('utf-8', 'replace'))
    except ValueError:
        return None


def join_txt_answer(answer: Dict[str, Any]) -> str:
    """Long TXT records come split into quoted strings; glue them back."""
    parts = []
    for record in answer.get('Answer') or []:
        data = str(record.get('data') or '').strip()
        chunks = re.findall(r'"([^"]*)"', data) if '"' in data else [data]
        parts.append(''.join(chunks))
    return ''.join(parts)


def _entry_links(entry: Dict[str, Any]) -> List[Tuple[str, str]]:
    """(name, url) pairs of an entry: its own url and those of its subLinks."""
    links = [(str(entry.get('name') or ''), str(entry.get('url') or ''))]
    for sub in entry.get('subLinks') or []:
        if isinstance(sub, dict):
            links.append((str(sub.get('name') or ''), str(sub.get('url') or '')))
    return links


def _clean(text: str) -> str:
    return ' '.join(text.replace('"', "'").split())


def tree_to_m3u(streams: List[Tuple[str, str, str]]) -> str:
    """M3U for (group, name, content_id) triples, first occurrence wins."""
    lines = ['#EXTM3U']
    seen: Set[str] = set()
    for group, name, content_id in streams:
        if content_id in seen:
            continue
        seen.add(content_id)
        lines.append(f'#EXTINF:-1 group-title="{_clean(group)}",{_clean(name) or content_id}')
        lines.append(f'acestream://{content_id}')
    return '\n'.join(lines) + '\n'


class MlpScraper(HTTPScraper):
    """Reads a MyLinkPaste code tree and serves it as an M3U list."""

    def __init__(self, url_obj: MlpURL, timeout: int = 25, retries: int = 2):
        super().__init__(url_obj, timeout, retries)
        self.headers = {'Accept': 'application/dns-json'}

    async def _txt(self, name: str) -> str:
        last_error: Optional[Exception] = None
        for endpoint in DOH_ENDPOINTS:
            url = f'{endpoint}?name={quote(name)}&type=TXT'
            try:
                body = await HTTPScraper.fetch_content(self, url)
                return join_txt_answer(json.loads(body))
            except Exception as e:  # try the next resolver
                last_error = e
        raise RuntimeError(f'No DNS-over-HTTPS answer for {name}: {last_error}')

    async def collect(self, code: str) -> List[Tuple[str, str, str]]:
        """Walk the tree from ``code``; (top group, name, content_id)."""
        streams: List[Tuple[str, str, str]] = []
        visited: Set[str] = set()

        async def walk(current: str, group: str, depth: int) -> None:
            if current in visited or depth > MAX_DEPTH or len(visited) >= MAX_CODES:
                return
            visited.add(current)
            text = await self._txt(f'{current}.{DOMAIN}') if depth == 0 else await self._txt_or_empty(current)
            data = decode_payload(text)
            if depth == 0 and not isinstance(data, list):
                raise RuntimeError(f'MyLinkPaste code {current} has no channel tree')
            for entry in data if isinstance(data, list) else []:
                if not isinstance(entry, dict):
                    continue
                name = str(entry.get('name') or '').strip()
                kind = str(entry.get('type') or '').lower()
                ref = entry.get('ref')
                if kind == 'category' and ref:
                    await walk(str(ref), group or name, depth + 1)
                    continue
                for link_name, link in _entry_links(entry):
                    for content_id in ACESTREAM_URL.findall(link):
                        streams.append((group or name, link_name or name, content_id.lower()))

        await walk(code, '', 0)
        return streams

    async def _txt_or_empty(self, code: str) -> str:
        """A dead branch must not sink the whole tree."""
        try:
            return await self._txt(f'{code}.{DOMAIN}')
        except RuntimeError as e:
            logger.warning(f'Skipping MyLinkPaste branch {code}: {e}')
            return ''

    async def fetch_content(self, url: str) -> str:
        code = MlpURL(url).code
        streams = await self.collect(code)
        logger.info(f'MyLinkPaste {code}: {len(streams)} acestream entries')
        return tree_to_m3u(streams)
