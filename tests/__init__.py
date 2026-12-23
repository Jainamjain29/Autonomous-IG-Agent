"""Test package initializer.

Opts out of automatic .env loading and blocks outbound external network access
so unit tests never read a developer's real .env or hang calling real APIs.
Localhost loopback (127.0.0.1, ::1, localhost) and Unix sockets remain allowed
for local test servers (e.g. test_tunnel.py) and Streamlit AppTest.
"""
import os
import socket

os.environ.setdefault("IG_AGENT_DISABLE_DOTENV", "1")

_ALLOWED_HOSTS = {"", "127.0.0.1", "::1", "localhost"}
_ORIG_SOCKET_CONNECT = socket.socket.connect
_ORIG_SOCKET_CONNECT_EX = socket.socket.connect_ex


def _check_allowed(sock, address):
    if sock.family == getattr(socket, "AF_UNIX", -1):
        return
    if isinstance(address, tuple) and address:
        host = str(address[0]).strip().lower()
        if host in _ALLOWED_HOSTS or host.startswith("127."):
            return
        raise RuntimeError(
            f"External network access blocked in tests: attempted connection to {address!r}"
        )


def _guarded_connect(self, address):
    _check_allowed(self, address)
    return _ORIG_SOCKET_CONNECT(self, address)


def _guarded_connect_ex(self, address):
    _check_allowed(self, address)
    return _ORIG_SOCKET_CONNECT_EX(self, address)


if not getattr(socket.socket.connect, "_ig_agent_guarded", False):
    _guarded_connect._ig_agent_guarded = True  # type: ignore[attr-defined]
    _guarded_connect_ex._ig_agent_guarded = True  # type: ignore[attr-defined]
    socket.socket.connect = _guarded_connect  # type: ignore[method-assign]
    socket.socket.connect_ex = _guarded_connect_ex  # type: ignore[method-assign]

# google.generativeai uses C++ gRPC (cygrpc), which bypasses socket.socket.connect.
try:
    import warnings
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        import google.generativeai as _genai  # type: ignore[import-untyped]

    def _blocked_genai(*args, **kwargs):
        raise RuntimeError(
            "External Gemini API call blocked in tests: mock google.generativeai.GenerativeModel."
        )

    if not getattr(_genai.GenerativeModel.generate_content, "_ig_agent_guarded", False):
        _blocked_genai._ig_agent_guarded = True  # type: ignore[attr-defined]
        _genai.GenerativeModel.generate_content = _blocked_genai  # type: ignore[method-assign]
except Exception:
    pass
