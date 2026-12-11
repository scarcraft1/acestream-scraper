"""HDHomeRun-style tuner routes (spec 7.1/7.2).

``hdhr_router`` is token-free by design -- a tuner client cannot send
credentials -- and is gated by ``TUNER_ALLOWED_NETWORKS`` instead. ``router``
carries the operator-facing ``/api/v1/tuner`` settings and status, which the
API token protects like every other ``/api/v1`` route.
"""
from __future__ import annotations

import time

import html
import logging
import re
from dataclasses import asdict
from typing import List, Optional
from urllib.parse import parse_qs

import anyio
import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy.orm import Session

from app.api.error_handlers import APIError
from app.api.auth import authenticated_player_url
from app.config.database import SessionLocal, get_db
from app.repositories.settings_repository import SettingsRepository
from app.schemas.tuner import TunerFirstSourceRequest, TunerSettingsResponse, TunerSettingsUpdate, TunerStatusResponse, TunerUrls
from app.services.engine_client import EngineClient, EngineRefusedError, EngineUnavailableError, playback_client_from_settings
from app.services.epg_service import EPGService
from app.services.player_service import player_service
from app.services.public_url_service import resolve_public_base_url
from app.services.relay_capture import relay_capture
from app.services.stream_relay import RELAY_HEADERS, ClosingStreamingResponse, EngineStreamError, relay_engine_stream, relay_registry
from app.services.tuner_network import get_tuner_gate, require_tuner_network
from app.services.tuner_service import TunerService, TunerSettings
from app.services.tuner_playback_service import ViewingCheckpoint, relay_ranked_streams
from app.services.attempt_end import AttemptFacts, end_of_attempt
from app.services.viewing_record import CHECKPOINT_SECONDS, is_viewer_report, reported, stored_set_aside
from app.services import channel_session
from app.services.channel_session import ChannelSession, NoSourceStarted, NoSources, TunerBusy, TunerEnvironment
from app.services.set_aside_sources import set_aside_sources
from app.services.ts_clock import ClockWatch, watch_clock
from app.services.tuner_probe_service import tuner_probe_service
from app.utils.stream_kind import is_acestream_id, is_http_id
from app.services import source_silence, tuner_first_source, tuner_playback_service, waiting_card

logger = logging.getLogger(__name__)

hdhr_router = APIRouter(prefix="/tuner", dependencies=[Depends(require_tuner_network)], tags=["hdhomerun"])
router = APIRouter()  # /api/v1/tuner settings + status

def _engine() -> EngineClient:
    """Read the configured engine URL through a session of its own.

    Deliberately not a ``Depends(get_db)`` parameter on the route: FastAPI
    releases a request-scoped session only after the response has been fully
    sent, so an hours-long relay would pin one pooled connection for the whole
    stream (5 + 10 overflow for the process) to serve a single settings read.
    """
    db = SessionLocal()
    try:
        return playback_client_from_settings(SettingsRepository(db))
    finally:
        db.close()


def _relay_settings() -> TunerSettings:
    with SessionLocal() as db:
        return TunerService(db).settings()


def _tuner_count() -> int:
    """The configured concurrent-relay cap, read through a session of its own
    for the same reason as :func:`_engine`."""
    db = SessionLocal()
    try:
        return TunerService(db).settings().tuner_count
    finally:
        db.close()


def _relay_client_factory(**kwargs) -> httpx.AsyncClient:
    return httpx.AsyncClient(**kwargs)


def _profile(request: Request) -> Optional[str]:
    """The list a relay request was made for (``?list=<id>``): Kodi cannot send
    headers, so the profile travels in the URL. None when it does not come."""
    raw = request.scope.get("query_string", b"")
    if not isinstance(raw, bytes):
        return None
    values = parse_qs(raw.decode("latin-1")).get("list")
    return values[0] if values and values[0] else None


def _client_address(request: Request) -> str:
    """The device a tuner request comes from, as the app sees it ('?' if
    the server gives no peer). Clients behind the Docker gateway share it."""
    return request.client.host if request.client else "?"


def _validate_content_id(content_id: str) -> str:
    if not is_acestream_id(content_id):
        # APIError, not HTTPException: the 403 and the 502s on this router all
        # answer with the {"error": {...}} envelope and this must match.
        raise APIError(
            code="INVALID_CONTENT_ID",
            message="content_id must be a 40-character hex string",
            status_code=422,
            context={"content_id": content_id},
        )
    return content_id.lower()


def _public(request: Request, db: Session) -> str:
    """The origin external clients must use for the URLs we hand out."""
    return resolve_public_base_url(request, SettingsRepository(db)).url


def _discover(request: Request, db: Session) -> dict:
    """The discover.json body, also the source of device.xml's fields."""
    service = TunerService(db)
    settings = service.settings()
    public = _public(request, db)
    return {
        "FriendlyName": settings.friendly_name, "Manufacturer": "Silicondust", "ModelNumber": "HDTC-2US",
        "FirmwareName": "hdhomeruntc_atsc", "FirmwareVersion": "20240101", "DeviceID": service.device_id(), "DeviceAuth": "",
        "BaseURL": f"{public}/tuner", "LineupURL": authenticated_player_url(request, f"{public}/tuner/lineup.json"), "TunerCount": settings.tuner_count,
    }


# --- HDHomeRun discovery -----------------------------------------------------
# All of these are include_in_schema=False: they are a device protocol Jellyfin
# and Plex speak, not part of the documented API.
@hdhr_router.get("/discover.json", include_in_schema=False)
def discover(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    return JSONResponse(_discover(request, db), headers={"Cache-Control": "no-store"})


@hdhr_router.get("/lineup.json", include_in_schema=False)
def lineup_json(request: Request, db: Session = Depends(get_db)) -> JSONResponse:
    public = _public(request, db)
    entries = TunerService(db).build_lineup().entries
    return JSONResponse(
        [{"GuideNumber": e.guide_number, "GuideName": e.guide_name, "URL": authenticated_player_url(request, f"{public}/tuner/channel/{e.tv_channel_id}.ts")} for e in entries],
        headers={"Cache-Control": "no-store"},
    )


@hdhr_router.get("/lineup_status.json", include_in_schema=False)
def lineup_status() -> dict:
    # No scan to run: the lineup is whatever the database holds right now.
    return {"ScanInProgress": 0, "ScanPossible": 0, "Source": "Cable", "SourceList": ["Cable"]}


@hdhr_router.api_route("/lineup.post", methods=["GET", "POST"], include_in_schema=False)
def lineup_post() -> Response:
    # Media servers post here to trigger a channel scan; accepting it is enough.
    return Response(status_code=200)


@hdhr_router.get("/device.xml", include_in_schema=False)
def device_xml(request: Request, db: Session = Depends(get_db)) -> Response:
    info = _discover(request, db)
    body = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<root xmlns="urn:schemas-upnp-org:device-1-0">\n'
        '  <specVersion><major>1</major><minor>0</minor></specVersion>\n'
        f'  <URLBase>{html.escape(info["BaseURL"])}</URLBase>\n'
        '  <device>\n'
        '    <deviceType>urn:schemas-upnp-org:device:MediaServer:1</deviceType>\n'
        f'    <friendlyName>{html.escape(info["FriendlyName"])}</friendlyName>\n'
        '    <manufacturer>Silicondust</manufacturer>\n'
        '    <modelName>HDTC-2US</modelName>\n'
        '    <modelNumber>HDTC-2US</modelNumber>\n'
        f'    <serialNumber>{info["DeviceID"]}</serialNumber>\n'
        f'    <UDN>uuid:{info["DeviceID"]}</UDN>\n'
        '  </device>\n'
        '</root>\n'
    )
    return Response(content=body, media_type="application/xml")


# --- guide and playlist exports ---------------------------------------------
@hdhr_router.get("/guide.xml", include_in_schema=False)
def guide_xml(db: Session = Depends(get_db)) -> Response:
    """XMLTV keyed by GuideNumber -- how a media server matches an HDHomeRun
    lineup to its guide. Uncompressed: some servers refuse a gzipped guide."""
    service = TunerService(db)
    return Response(content=service.build_guide_xml(service.build_lineup()), media_type="application/xml",
                    headers={"Cache-Control": "no-store"})


@hdhr_router.get("/playlist.m3u", include_in_schema=False)
def playlist_m3u(request: Request, db: Session = Depends(get_db)) -> PlainTextResponse:
    """The same lineup as an M3U, for servers configured with an M3U tuner."""
    service = TunerService(db)
    content = service.build_playlist_m3u(service.build_lineup(), _public(request, db))
    base = _public(request, db)
    content = re.sub(re.escape(base) + r'/tuner/[^\s"<>]+', lambda match: authenticated_player_url(request, match.group(0)), content)
    return PlainTextResponse(content,
                             headers={"Cache-Control": "no-store"})


@hdhr_router.head('/source/{content_id}.ts', include_in_schema=False)
@hdhr_router.get('/source/{content_id}.ts', include_in_schema=False)
async def tuner_http_source(content_id: str, request: Request):
    """A stored HTTP source uses the bounded, credential-preserving TS relay."""
    from app.services.watch_service import imported_stream
    if not is_http_id(content_id) or not await run_in_threadpool(imported_stream, content_id):
        raise HTTPException(404, 'Channel not found')
    if request.method == 'HEAD':
        return Response(status_code=200, headers=RELAY_HEADERS)
    limit = await run_in_threadpool(_tuner_count)
    label = f"tuner:{request.client.host if request.client else '?'}"
    claim = relay_registry.try_open(content_id, label, limit, profile=_profile(request))
    if claim is None:
        raise HTTPException(503, 'All tuner slots are in use')
    iterator = None
    try:
        settings = await run_in_threadpool(_relay_settings)
        iterator = relay_ranked_streams(None, [content_id], label, claim, client_factory=_relay_client_factory,
            attempt_seconds=settings.source_start_seconds, startup_budget_seconds=settings.startup_budget_seconds)
        first = await anext(iterator)
    except BaseException as error:
        if iterator:
            await iterator.aclose()
        relay_registry.close(claim.id)
        if isinstance(error, (EngineStreamError, EngineUnavailableError, StopAsyncIteration)):
            raise HTTPException(502, 'The source could not start playback') from None
        raise
    async def body():
        try:
            yield first
            async for chunk in iterator:
                yield chunk
        finally:
            await iterator.aclose()
    return ClosingStreamingResponse(body(), headers=RELAY_HEADERS)


@hdhr_router.get("/epg.xml", include_in_schema=False)
def epg_xml(db: Session = Depends(get_db)) -> Response:
    """XMLTV keyed by source-qualified EPG identities, restricted to the lineup: the guide
    that goes with playlist.m3u, whose tvg-ids are those same ids."""
    ids = [entry.tv_channel_id for entry in TunerService(db).build_lineup().entries]
    return Response(content=EPGService(db).generate_epg_xml(tv_channel_ids=ids), media_type="application/xml",
                    headers={"Cache-Control": "no-store"})



# --- stream relay ------------------------------------------------------------
# GET and HEAD are two registrations of one handler rather than a single
# api_route(methods=["GET", "HEAD"]): FastAPI derives the operation id from the
# route name, so one route serving both methods emits the same operationId
# twice and the OpenAPI document is no longer valid.
class _Viewing:
    """What a loose-source viewing needs to tell the source's video from the waiting
    card the route may send in between, and the time the source was silent."""

    def __init__(self) -> None:
        self.silent = 0.0
        self._video: dict = {}

    def silent_for(self, seconds: float) -> None:
        self.silent += seconds

    async def tally(self, source):
        # The chunk objects pass through unchanged, so the card's (other
        # objects) are told apart by identity. Kept until asked about: the card
        # wrapper reads one chunk ahead.
        try:
            async for chunk in source:
                self._video[id(chunk)] = chunk
                yield chunk
        finally:
            with anyio.CancelScope(shield=True):
                await source.aclose()

    def is_video(self, chunk: bytes) -> bool:
        return self._video.pop(id(chunk), None) is not None


@hdhr_router.head("/stream/{content_id}.ts", include_in_schema=False)
@hdhr_router.get(
    "/stream/{content_id}.ts",
    summary="MPEG-TS relay of one channel",
    response_class=Response,
    responses={200: {"content": {"video/mp2t": {"schema": {"type": "string", "format": "binary"}}}}},
)
async def tuner_stream(content_id: str, request: Request):
    """Relays the engine's MPEG-TS bytes. Unknown query params (transcode,
    duration) are ignored. HEAD answers headers only and never starts a
    session."""
    content_id = _validate_content_id(content_id)
    if request.method == "HEAD":
        return Response(status_code=200, headers=RELAY_HEADERS)
    # Claim a tuner slot before anything slow happens. The registry counts and
    # claims under one lock, so two clients arriving together cannot both pass
    # a check whose slot the other is about to take -- the engine start that
    # follows takes seconds, which is all the room a check-then-act cap needs
    # to be overshot. The relay adopts the claim and releases it when it ends.
    limit = await run_in_threadpool(_tuner_count)
    peer = _client_address(request)
    claim = relay_registry.try_open(content_id, f"tuner:{peer}", limit, profile=_profile(request))
    if claim is None:
        raise APIError(
            code="TUNER_BUSY",
            message=f"All {limit} tuner slots are in use",
            status_code=503,
            context={"limit": limit},
        )
    try:
        # The settings read is a blocking DB call: keep it off the event loop.
        relay_settings = await run_in_threadpool(_relay_settings)
        deadline = time.monotonic() + min(relay_settings.source_start_seconds, relay_settings.startup_budget_seconds)
        try:
            engine = await run_in_threadpool(_engine)
        except EngineUnavailableError as exc:
            raise APIError(code="ENGINE_UNAVAILABLE", message=str(exc), status_code=502, context={"content_id": content_id}) from exc
        capture_label = f"fuente{content_id[:8]}"
        first_deadline = deadline
        start_wait = min(relay_settings.source_start_seconds, relay_settings.startup_budget_seconds)
        watches: List[ClockWatch] = []
        viewing = _Viewing()

        def open_attempt():
            # The claim stays ours across attempts (release_claim=False): the slot
            # and the presence flag are the same source and profile. A retry gets
            # a start deadline of its own; the first one is already running. Each
            # attempt has its own clock watch: a new session comes in with another
            # base or replays its buffer, which is not the old session jumping back.
            attempt_deadline = first_deadline if not watches else time.monotonic() + start_wait
            watch = ClockWatch(content_id, capture_label=capture_label)
            watches.append(watch)
            return watch_clock(relay_engine_stream(
                engine, content_id, f"tuner:{peer}", client_factory=_relay_client_factory, claim=claim,
                release_claim=False, startup_deadline=attempt_deadline,
                read_seconds=relay_settings.source_start_seconds), content_id, watch)

        # What this source sends is kept in memory when capture is on, to save
        # when its clock flaps: ONE memory ("fuente<id8>") for the whole
        # response, retries included, and before the waiting card, which is not
        # the source's.
        # (tap with capture off does not close what it wraps, so the source is
        # closed here too, below.)
        source = viewing.tally(source_silence.retry_silent_source(
            open_attempt, content_id, route='individual', start_seconds=start_wait, on_back=viewing.silent_for,
            errors=(EngineStreamError, EngineUnavailableError, EngineRefusedError)))
        iterator = relay_capture.tap(source, capture_label)
        if relay_settings.waiting_card_seconds > 0:
            # Only once video has flowed: the card keeps Kodi's connection alive
            # while a silent source is asked again. Before that, as before: nothing.
            iterator = waiting_card.with_waiting_card(
                iterator, await run_in_threadpool(waiting_card.load_card), after=None,
                midstream_after=source_silence.CARD_MIDSTREAM_SECONDS)
        # The first chunk is pulled here so an engine failure becomes a 502 body
        # instead of a truncated 200 stream. Every path that does not hand the
        # iterator to a response closes the engine's connection pool itself.
        try:
            first = await iterator.__anext__()
        except EngineRefusedError as exc:
            engine.close()
            raise APIError(code="ENGINE_REFUSED", message=str(exc), status_code=502, context={"content_id": content_id}) from exc
        except EngineUnavailableError as exc:
            engine.close()
            raise APIError(code="ENGINE_UNAVAILABLE", message=str(exc), status_code=502, context={"content_id": content_id}) from exc
        except EngineStreamError as exc:
            engine.close()
            raise APIError(code="ENGINE_STREAM_FAILED", message=str(exc), status_code=502, context={"content_id": content_id}) from exc
        except StopAsyncIteration:
            engine.close()
            relay_registry.close(claim.id)
            return Response(status_code=200, headers=RELAY_HEADERS)
        except BaseException:
            # Cancelled with a read already pending: the card wrapper closes the tap,
            # which with capture off leaves the source open (and its engine session).
            with anyio.CancelScope(shield=True):
                await source.aclose()
            engine.close()
            raise
    except BaseException:
        # Nothing is streaming, so the slot has to go back now -- including on
        # a cancelled request, which no generator is left to finalise. Closing
        # a claim the relay already released is a no-op.
        relay_registry.close(claim.id)
        raise

    async def body():
        # Kodi's double GET makes short responses here too, so only a viewing
        # past CHECKPOINT_SECONDS is written; then it is kept up to date while
        # it plays. A source whose clock kept going back is recorded against
        # it, as the channel relay does.
        checkpoint = ViewingCheckpoint(content_id, None)
        started = time.monotonic()
        played = 0.0
        cut: BaseException | None = None
        jumpy = lambda: any(watch.jumpy for watch in watches)  # noqa: E731
        try:
            yield first
            viewing.is_video(first)
            async for chunk in iterator:
                yield chunk
                if viewing.is_video(chunk):
                    # Neither the waiting card nor the seconds the source was silent are playing.
                    played = time.monotonic() - started - viewing.silent
                    checkpoint.tick(played, reported('jumpy' if jumpy() else 'ok', claim))
        except (EngineStreamError, EngineUnavailableError, EngineRefusedError) as exc:
            # The engine went silent or dropped mid-stream. There is no other
            # source to go on to here, so the stream just ends: a cut, not a
            # good viewing, and not a server error either.
            cut = exc
            logger.info("TV relay source ended content_id=%s reason=%s route=individual after %.1f s",
                        content_id, type(exc.__cause__ or exc).__name__, played)
        finally:
            await iterator.aclose()
            with anyio.CancelScope(shield=True):
                await source.aclose()
            engine.close()
            relay_registry.close(claim.id)
            # Classified as the channel relay does (attempt_end); there is no
            # other source to go on to, so the set-aside only shapes the next
            # openings and the ranking.
            end = end_of_attempt(AttemptFacts(
                error=_as_channel_error(cut), first_byte=True, played=played, looping=jumpy(),
                stuttering=any(watch.stuttering for watch in watches),
                flapping=any(watch.flapping for watch in watches)))
            if end.set_aside:
                set_aside_sources.record(content_id, end.set_aside)
            stored = stored_set_aside(end.set_aside)
            if claim.problem:
                checkpoint.finish(claim.problem, played, stored)
            elif end.outcome in ('jumpy', 'stutter') or cut is not None or played >= CHECKPOINT_SECONDS:
                # A viewing shorter than a checkpoint is Kodi's double GET: it says nothing.
                checkpoint.finish(end.outcome, sum(watch.watched_seconds for watch in watches)
                                  if end.outcome == 'jumpy' else played, stored)

    return ClosingStreamingResponse(body(), headers=RELAY_HEADERS)


def _as_channel_error(error: BaseException | None) -> BaseException | None:
    """What the channel relay would have seen: its own silence deadline raises
    TimeoutError where this route has only httpx's read timeout (the relay
    wraps it in EngineStreamError), so a source that went silent is a stall here too."""
    if isinstance(error, EngineStreamError) and isinstance(error.__cause__, httpx.ReadTimeout):
        return TimeoutError()
    return error


def _refresh_while_playing() -> bool:
    return channel_session.refresh_while_playing()


def _switch_on_failure() -> bool:
    return channel_session.switch_on_failure()


def _channel_candidates(tv_channel_id: int, *, include_offline: bool = False) -> List[str]:
    db = SessionLocal()
    try:
        if include_offline:
            return set_aside_sources.order(TunerService(db).stream_ids(tv_channel_id))
        return channel_session.channel_order(db, tv_channel_id)
    finally:
        db.close()


def _channel_environment() -> TunerEnvironment:
    """The channel session reads the same configuration as the other relays,
    through this module's readers (looked up on each use, as before)."""
    return TunerEnvironment(engine=lambda: _engine(), settings=lambda: _relay_settings(), slots=lambda: _tuner_count(),
                            client_factory=lambda **kwargs: _relay_client_factory(**kwargs), probes=tuner_probe_service,
                            switch_on_failure=lambda: _switch_on_failure(),
                            refresh_while_playing=lambda: _refresh_while_playing(),
                            candidates=lambda tv_channel_id: _channel_candidates(tv_channel_id),
                            last_resort=lambda tv_channel_id: _channel_candidates(tv_channel_id, include_offline=True),
                            relay=lambda *args, **kwargs: relay_ranked_streams(*args, **kwargs))


@hdhr_router.head("/channel/{tv_channel_id}.ts", include_in_schema=False)
@hdhr_router.get("/channel/{tv_channel_id}.ts", response_class=Response,
    summary="TV channel MPEG-TS with automatic source failover",
    responses={200: {"content": {"video/mp2t": {"schema": {"type": "string", "format": "binary"}}}}})
async def tuner_channel(tv_channel_id: int, request: Request):
    session = ChannelSession(tv_channel_id, _client_address(request), _channel_environment(), profile=_profile(request))
    try:
        await session.check()
        if request.method == "HEAD":
            return Response(status_code=200, headers=RELAY_HEADERS)
        stream = await session.start()
    except NoSources as exc:
        raise APIError(code="NO_ONLINE_STREAMS", message=str(exc), status_code=503) from None
    except TunerBusy as exc:
        raise APIError(code="TUNER_BUSY", message=str(exc), status_code=503) from None
    except NoSourceStarted as exc:
        raise APIError(code="CHANNEL_STREAM_FAILED", message=str(exc), status_code=502) from exc.__cause__
    if stream is None:
        # A newer GET of the channel took the opening over before this one
        # sent anything.
        return Response(status_code=200, headers=RELAY_HEADERS)
    return ClosingStreamingResponse(relay_capture.tap(stream, f"canal{tv_channel_id}"), headers=RELAY_HEADERS)


# Fork: a watcher on the box (or someone watching) saves what the relays sent
# in the last minutes. Off unless TUNER_CAPTURE_MB is set (relay_capture).
@hdhr_router.post('/capture', include_in_schema=False)
async def tuner_capture(reason: str = Query('manual')):
    if not relay_capture.enabled:
        raise HTTPException(404, 'Relay capture is off (TUNER_CAPTURE_MB)')
    return {'files': await relay_capture.save(reason)}


# Device protocol, like the routes above: out of the documented API.
@hdhr_router.post('/report', include_in_schema=False)
async def tuner_report(request: Request, problem: str = Query(...)):
    """The viewer reports the source they are watching now (the Kodi add-on's
    menu): its viewing is recorded as ``problem``, which counts against the
    source when sources are ranked next time. 404 when this client is watching nothing."""
    if not is_viewer_report(problem):
        raise HTTPException(400, 'Unknown problem')
    content_id = relay_registry.report(f"tuner:{_client_address(request)}", problem)
    if content_id is None:
        raise HTTPException(404, 'Nothing is playing for this client')
    logger.info("TV relay source reported content_id=%s problem=%s", content_id, problem)
    return {'content_id': content_id, 'problem': problem}


# --- operator API (/api/v1/tuner, token-gated) -------------------------------
@router.get("/settings", response_model=TunerSettingsResponse, summary="Tuner settings")
def get_tuner_settings(db: Session = Depends(get_db)) -> TunerSettingsResponse:
    return TunerSettingsResponse(**asdict(TunerService(db).settings()))


@router.put("/settings", response_model=TunerSettingsResponse, summary="Change the tuner settings")
def update_tuner_settings(payload: TunerSettingsUpdate, db: Session = Depends(get_db)) -> TunerSettingsResponse:
    return TunerSettingsResponse(**asdict(TunerService(db).update_settings(**payload.model_dump(exclude_none=True))))


@router.get("/status", response_model=TunerStatusResponse, summary="Lineup, URLs and allowlist state")
def tuner_status(request: Request, db: Session = Depends(get_db)) -> TunerStatusResponse:
    """Everything the Integrations page needs to explain the tuner: the lineup
    it would serve, the URLs to paste into a media server, and whether the
    allowlist can actually tell this caller apart from any other."""
    service = TunerService(db)
    lineup = service.build_lineup()
    public = _public(request, db)
    gate = get_tuner_gate()
    peer = (getattr(request.state, "peer", None) or (None, 0))[0]
    client_ip = request.client.host if request.client else None
    forwarded = bool(getattr(request.state, "forwarded", False))
    source = gate.classify_source(peer, forwarded)
    warnings: List[str] = []
    if source in ("docker-gateway", "loopback") and not forwarded:
        # Every client arrives as the same address, so the allowlist is a no-op.
        warnings.append("TUNER_ALLOWLIST_INEFFECTIVE")
    if lineup.overflow:
        warnings.append("TUNER_LINEUP_CAPPED")
    return TunerStatusResponse(
        channel_count=len(lineup.entries), renumbered=[asdict(entry) for entry in lineup.renumbered], overflow=lineup.overflow,
        device_id=service.device_id(),
        urls=TunerUrls(tuner=f"{public}/tuner", lineup=f"{public}/tuner/lineup.json", guide=f"{public}/tuner/guide.xml",
                       playlist=f"{public}/tuner/playlist.m3u", epg=f"{public}/tuner/epg.xml",
                       stream_template=f"{public}/tuner/channel/{{tv_channel_id}}.ts"),
        ffmpeg_available=player_service.capabilities()["ffmpeg_available"],
        allowed_networks=gate.allowed_networks, client_ip=client_ip, peer=peer,
        client_allowed=gate.is_allowed(peer) and gate.is_allowed(client_ip), client_source=source, warnings=warnings,
        recent_denials=[asdict(denial) for denial in gate.recent_denials()],
    )


# Device protocol for a client such as a Kodi skin, like the discovery routes:
# out of the documented API.
@hdhr_router.post("/channel/{tv_channel_id}/first-source", status_code=204, include_in_schema=False)
def choose_first_source(tv_channel_id: int, payload: TunerFirstSourceRequest, request: Request,
                        db: Session = Depends(get_db)) -> Response:
    """The next opening of this channel from this device starts with
    ``payload.source``; the client then opens the channel through the PVR as
    always. The rules are tuner_first_source's."""
    if payload.source not in TunerService(db).stream_ids(tv_channel_id):
        raise APIError(code="SOURCE_NOT_ON_CHANNEL", message="The source does not belong to this channel",
                       status_code=404, context={"tv_channel_id": tv_channel_id})
    tuner_first_source.choose_first_source(_client_address(request), tv_channel_id, payload.source)
    return Response(status_code=204)


@hdhr_router.delete("/channel/{tv_channel_id}/first-source", status_code=204, include_in_schema=False)
def clear_first_source(tv_channel_id: int, request: Request) -> Response:
    """Automatic order again for the next opening from this device."""
    tuner_first_source.clear_choice(_client_address(request), tv_channel_id)
    return Response(status_code=204)


# Must stay the last route on hdhr_router: it matches every /tuner/* path.
@hdhr_router.api_route("/{path:path}", methods=["GET", "HEAD", "POST"], include_in_schema=False)
async def tuner_not_found(path: str):
    # Tuner clients must never receive the SPA's index.html for a typo'd path.
    raise HTTPException(status_code=404, detail="Unknown tuner path")
