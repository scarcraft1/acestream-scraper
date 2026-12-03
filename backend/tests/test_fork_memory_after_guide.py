"""Fork: the guide refresh gives memory back and GET /epg/xml is reused briefly."""
import gc
import time
import weakref
import xml.etree.ElementTree as ET

import pytest

from app.services import epg_xml_cache
from app.services.epg_xmltv import _iter_elements
from app.utils.memory import release_memory

DOCS = [
    b'<tv><channel id="a"><display-name>A</display-name></channel>'
    b'<programme channel="a" start="1" stop="2"><title>x</title><category>c</category></programme>'
    b'<wrap><channel id="b"/></wrap></tv>',
    b"<tv/>",
]


@pytest.mark.parametrize("doc", DOCS)
@pytest.mark.parametrize("tag", ["channel", "programme", "display-name"])
def test_streamed_elements_match_the_whole_tree(doc, tag):
    whole = [ET.tostring(e) for e in ET.fromstring(doc).findall(".//" + tag)]
    streamed = [ET.tostring(e) for e in _iter_elements(doc, tag)]
    assert streamed == whole


def test_streamed_elements_reject_broken_xml_like_the_tree():
    with pytest.raises(ET.ParseError):
        list(_iter_elements(b"<tv><channel id='a'></tv>", "channel"))


def test_release_memory_never_raises():
    release_memory("test")


def test_recent_xml_is_reused_only_for_the_same_request(monkeypatch):
    cache = epg_xml_cache.RecentXml()
    now = [1000.0]
    monkeypatch.setattr(epg_xml_cache.time, "monotonic", lambda: now[0])
    cache.put(("a",), "guide")
    assert cache.get(("a",)) == "guide"
    assert cache.get(("b",)) is None
    now[0] += cache.TTL_SECONDS + 1
    assert cache.get(("a",)) is None
    cache.put(("a",), "guide")
    cache.clear()
    assert cache.get(("a",)) is None


def test_second_guide_request_is_not_built_again(client, monkeypatch):
    from app.services.epg_service import EPGService

    calls = []
    original = EPGService.generate_epg_xml

    def counting(self, *args, **kwargs):
        calls.append(kwargs)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(EPGService, "generate_epg_xml", counting)
    first = client.get("/api/v1/epg/xml")
    second = client.get("/api/v1/epg/xml")
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert len(calls) == 1
    client.get("/api/v1/epg/xml?days_forward=2")
    assert len(calls) == 2



def test_cached_guide_is_served_byte_for_byte_like_the_built_one(client, monkeypatch):
    from app.services.epg_service import EPGService

    guide = '<?xml version="1.0" encoding="UTF-8"?>\n<tv><programme><title>Fútbol €</title></programme></tv>'
    monkeypatch.setattr(EPGService, "generate_epg_xml", lambda self, **kwargs: guide)
    first = client.get("/api/v1/epg/xml")
    second = client.get("/api/v1/epg/xml")
    for response in (first, second):
        assert response.status_code == 200
        assert response.content == guide.encode("utf-8")
        assert response.headers["content-type"] == "application/xml"
        assert response.headers["content-disposition"] == "attachment; filename=epg.xml"
    assert isinstance(epg_xml_cache.recent_xml.get((None, False, 1, 7)), bytes)

def test_recent_xml_lets_an_expired_guide_go_without_being_asked():
    class Guide:
        pass

    cache = epg_xml_cache.RecentXml()
    cache.TTL_SECONDS = 0.05
    guide = Guide()
    alive = weakref.ref(guide)
    cache.put(("a",), guide)
    del guide
    deadline = time.monotonic() + 5
    while alive() is not None and time.monotonic() < deadline:
        time.sleep(0.02)
        gc.collect()
    assert alive() is None


def test_recent_xml_expiry_of_an_old_guide_keeps_the_newer_one():
    cache = epg_xml_cache.RecentXml()
    cache.put(("a",), "old")
    old_generation = cache._generation
    cache.put(("a",), "new")
    cache._expire(old_generation)
    assert cache.get(("a",)) == "new"
