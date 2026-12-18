"""Test configuration.

Windows only: the HA harness blocks sockets and forces a Proactor loop that
aiodns rejects. On Linux/WSL (recommended for tests/test_integration.py) none
of this applies.
"""

import sys

if sys.platform == "win32":
    try:
        import pytest_socket

        pytest_socket.disable_socket = lambda *a, **k: None
        pytest_socket.socket_allow_hosts = lambda *a, **k: None
    except ImportError:
        pass
