"""Test configuration.

The HA test harness blocks sockets; our integration tests talk to local fake
servers on 127.0.0.1, so neutralise the blocker (needed on Windows where the
default Proactor loop opens a socketpair).
"""

import pytest_socket

pytest_socket.disable_socket = lambda *a, **k: None
pytest_socket.socket_allow_hosts = lambda *a, **k: None

import asyncio
import sys

import pytest

if sys.platform == "win32":

    @pytest.fixture(scope="session")
    def event_loop_policy():
        """aiodns (used by HA) needs a selector loop on Windows."""
        return asyncio.WindowsSelectorEventLoopPolicy()
