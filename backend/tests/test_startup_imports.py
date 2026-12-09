"""Fork: what the app imports before it can answer (09-12).

At power-on the TV box's player waits for the channel list, and the app's own
import was most of that wait on the box's loaded ARM CPU. Telethon alone was a
fifth of it, and only Telegram sources need it: it is imported on first use.
"""
import subprocess
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]


def test_importing_the_app_does_not_import_telethon():
    result = subprocess.run(
        [sys.executable, '-c', "import sys, main; print('telethon' in sys.modules)"],
        cwd=BACKEND, capture_output=True, text=True, timeout=120,
        env={'PYTHONPATH': str(BACKEND), 'PATH': '/usr/bin:/bin'})
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == 'False'


def test_telethon_errors_still_resolve_on_first_use():
    from telethon import errors as real
    from app.services.telegram import manager
    assert manager.errors.FloodWaitError is real.FloodWaitError
    assert manager.Manager().factory.__name__ == 'Transport'
