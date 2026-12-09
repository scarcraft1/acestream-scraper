"""Fork: Tor, ZeroNet and the checking engines start at a lower CPU priority
(entrypoint.sh ``lower_priority``, BACKGROUND_NICE), so at power-on the app
gets the CPU first (09-12)."""
import re
import subprocess
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[2] / 'entrypoint.sh'


def _function() -> str:
    text = ENTRYPOINT.read_text()
    return re.search(r'^lower_priority\(\) \{.*?^\}', text, re.S | re.M).group(0)


def _nice_in_background(value):
    env_line = '' if value is None else f'BACKGROUND_NICE={value!r}; '
    script = f"log() {{ echo \"$*\" >&2; }}\n{_function()}\n{env_line}" \
             "{ lower_priority; ps -o ni= -p $BASHPID; } & wait"
    out = subprocess.run(['bash', '-c', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    return int(out.stdout.strip())


@pytest.mark.parametrize('value, expected', [(None, 0), ('0', 0), ('10', 10), ('nope', 0), ('-5', 0)])
def test_background_services_get_the_nice_value_asked_for(value, expected):
    base = _nice_in_background(None)
    assert _nice_in_background(value) == max(base, expected)


def test_only_services_nobody_watches_are_lowered():
    text = ENTRYPOINT.read_text()
    lowered = re.findall(r'\{ lower_priority; (supervise_\w+ "[^"]*")', text)
    assert lowered == ['supervise_service "Tor"', 'supervise_service "ZeroNet"',
                       'supervise_engine "exec /opt/acestream/start-check-engine"',
                       'supervise_engine "CHECK_ENGINE_INDEX=$check_index exec /opt/acestream/start-check-engine"']
