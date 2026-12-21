import os
import tempfile

import pytest

from cfq_tunnel import cloudflared


@pytest.fixture(autouse=True)
def no_real_cloudflared(monkeypatch):
    """
    Tests start stand-in scripts, never the installed cloudflared: every real start asks Cloudflare for a
    quick tunnel, and enough of those get the machine rate-limited.
    """
    start = cloudflared.start

    def guarded(binary, *args, **kwargs):
        stand_in = os.path.realpath(binary).startswith(os.path.realpath(tempfile.gettempdir()) + os.sep)
        if os.path.exists(binary) and not stand_in:
            raise AssertionError(f"a test tried to start the real cloudflared at {binary}")
        return start(binary, *args, **kwargs)

    monkeypatch.setattr(cloudflared, "start", guarded)
