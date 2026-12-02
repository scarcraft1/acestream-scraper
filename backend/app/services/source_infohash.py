"""Fork: the infohash kept for each source (``acestream_channels.infohash``).

Engines name a source's infohash in every start answer. Kept, playback asks
for it instead of the content id: no content-id catalog lookup on the way in.
A content id always leads to the same infohash, so a kept one is never stale.
"""
from __future__ import annotations

import re
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from app.models.models import AcestreamChannel

_HEX40 = re.compile(r"[0-9a-f]{40}")


def as_infohash(value: object) -> Optional[str]:
    text = str(value or "").strip().lower()
    return text if _HEX40.fullmatch(text) else None


class SourceInfohashes:
    """Reads and writes the kept infohash in its own short session."""

    def __init__(self, bind) -> None:
        self._bind = bind

    def known(self, content_id: str) -> Optional[str]:
        with Session(bind=self._bind) as db:
            row = (db.query(AcestreamChannel.infohash)
                   .filter(func.lower(AcestreamChannel.id) == content_id.lower()).first())
        return as_infohash(row[0]) if row else None

    def learned(self, content_id: str, infohash: object) -> None:
        value = as_infohash(infohash)
        if value is None or value == content_id.lower():
            return
        with Session(bind=self._bind) as db:
            changed = (db.query(AcestreamChannel)
                       .filter(func.lower(AcestreamChannel.id) == content_id.lower(),
                               (AcestreamChannel.infohash.is_(None)) | (AcestreamChannel.infohash != value))
                       .update({AcestreamChannel.infohash: value}, synchronize_session=False))
            if changed:
                db.commit()
