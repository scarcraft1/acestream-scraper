"""Streams that enter by saved searches or Telegram are matched to an existing TV channel."""
import pytest
from app.models.models import AcestreamChannel, TVChannel
from app.schemas.extraction import ExtractedChannel
from app.services.import_exclusion_service import PolicySnapshot
from app.services.incremental_ingestion_service import ingest_records
from app.services.search_import_service import apply_candidates
from app.services.tv_matching_service import normalize_name, name_score

A, B, C = ('a' * 40, 'b' * 40, 'c' * 40)


@pytest.mark.parametrize('stream', [
    'Canal Prueba 1 1080p *',
    'CANAL PRUEBA 1 720p',
    'Canal Prueba 1 FHDp ** --> ALGO',
    'Canal Prueba 1 · ALGO',
    'Canal Prueba 1 HD ·ALGO',
])
def test_name_comparison_ignores_resolution_star_and_tails(stream):
    assert name_score(normalize_name('Canal Prueba 1'), normalize_name(stream)) == (0.99, 'Normalized name')


@pytest.mark.parametrize('stream', ['Canal Prueba 2 1080p', 'Canal Prueba 1 Plus · ALGO'])
def test_name_comparison_keeps_identity(stream):
    assert name_score(normalize_name('Canal Prueba 1'), normalize_name(stream)) is None


def _candidate(cid, name):
    return dict(infohash=cid, name=name, content_id=cid, decision='resolved')


def test_saved_search_rows_are_matched_to_their_channel(db_session):
    tv = TVChannel(name='Canal Prueba 1')
    db_session.add(tv)
    db_session.commit()
    result = apply_candidates(db_session, [_candidate(A, 'Canal Prueba 1 1080p *'),
                                           _candidate(B, 'Canal Desconocido 9')], PolicySnapshot(1, ()))
    db_session.commit()
    assert result.added == 2
    assert db_session.get(AcestreamChannel, A).tv_channel_id == tv.id
    assert db_session.get(AcestreamChannel, B).tv_channel_id is None
    assert db_session.query(TVChannel).count() == 1


def test_saved_search_dry_run_assigns_nothing(db_session):
    db_session.add(TVChannel(name='Canal Prueba 1'))
    db_session.commit()
    apply_candidates(db_session, [_candidate(A, 'Canal Prueba 1')], PolicySnapshot(1, ()), dry_run=True)
    assert db_session.get(AcestreamChannel, A) is None


def test_saved_search_existing_rows_keep_their_assignment(db_session):
    one, two = TVChannel(name='Canal Prueba 1'), TVChannel(name='Canal Prueba 2')
    db_session.add_all([one, two])
    db_session.commit()
    db_session.add(AcestreamChannel(id=A, name='Canal Prueba 1', tv_channel_id=two.id))
    db_session.add(AcestreamChannel(id=B, name='Canal Prueba 1'))
    db_session.commit()
    result = apply_candidates(db_session, [_candidate(A, 'Canal Prueba 1'), _candidate(B, 'Canal Prueba 1')],
                              PolicySnapshot(1, ()))
    db_session.commit()
    assert result.added == 0 and result.existing == 2
    assert db_session.get(AcestreamChannel, A).tv_channel_id == two.id
    assert db_session.get(AcestreamChannel, B).tv_channel_id is None


def test_saved_search_without_automatic_matching_leaves_rows_loose(db_session):
    db_session.add(TVChannel(name='Canal Prueba 1'))
    db_session.commit()
    apply_candidates(db_session, [_candidate(A, 'Canal Prueba 1')], PolicySnapshot(1, ()), match_channels=False)
    db_session.commit()
    assert db_session.get(AcestreamChannel, A).tv_channel_id is None


def test_telegram_rows_with_resolution_star_and_tail_are_matched(db_session):
    tv = TVChannel(name='Canal Prueba 1')
    db_session.add(tv)
    db_session.commit()
    ingest_records(db_session, [ExtractedChannel(channel_id=A, name='Canal Prueba 1 1080p * · ALGO'),
                                ExtractedChannel(channel_id=B, name='Canal Prueba 1 720p *'),
                                ExtractedChannel(channel_id=C, name='Otro Canal 3')], 'telegram-source:1')
    db_session.commit()
    assert [db_session.get(AcestreamChannel, i).tv_channel_id for i in (A, B, C)] == [tv.id, tv.id, None]
