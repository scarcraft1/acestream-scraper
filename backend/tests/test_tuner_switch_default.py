"""Switching to another source mid-response is off unless the setting turns it on.

The fork used to turn it on in the code. Now the box stores the setting, and
the code keeps develop's default.
"""
import pytest


@pytest.mark.parametrize('stored, expected', [(None, False), ('true', True), ('false', False)])
def test_the_switch_is_read_from_the_settings_and_off_by_default(db_session, monkeypatch, stored, expected):
    from app.api.endpoints import tuner
    from app.repositories.settings_repository import SettingsRepository
    from app.services import channel_session
    monkeypatch.setattr(channel_session, 'SessionLocal', lambda: db_session)
    monkeypatch.setattr(db_session, 'close', lambda: None)
    if stored is not None:
        SettingsRepository(db_session).set_setting('tuner_switch_on_failure', stored)
    assert tuner._switch_on_failure() is expected
