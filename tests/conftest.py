import httpx
import pytest


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Nothing here may reach Spotify or Google: a call no test answers fails as if offline."""
    for name in ("post", "get"):
        real = getattr(httpx, name)

        def call(url, *a, _real=real, **k):
            if not str(url).startswith("http://127.0.0.1"):   # a server the test itself started
                raise httpx.ConnectError(f"no network in tests: {url}")
            return _real(url, *a, **k)
        monkeypatch.setattr(httpx, name, call)
