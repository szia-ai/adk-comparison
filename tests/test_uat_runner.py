"""Offline end-to-end smoke test of the UAT runner against a live echo backend.

Proves `make uat` mechanics work without any API key: a real uvicorn server on
a free port, a scripted debtor simulator, and the assertion+report pipeline.
The echo handler is non-compliant by design, so the run must FAIL cleanly
(exit code 1 with per-persona failure messages), not crash.
"""

import asyncio
import socket

import pytest
import uvicorn

from shared.adapter import create_adapter_app
from tests.echo_handler import EchoHandler
from tests.personas import HANGUP_TOKEN


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
async def echo_server(test_config, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "offline-test")
    monkeypatch.setenv("LOG_DIR", str(test_config.log_dir.relative_to(test_config.log_dir.parent)))
    port = _free_port()
    app = create_adapter_app(EchoHandler(), test_config)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error", lifespan="on")
    )
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 — uvicorn exposes a flag, not an Event
        await asyncio.sleep(0.02)
    yield port, test_config
    server.should_exit = True
    await task


async def test_run_uat_offline_against_echo(echo_server, monkeypatch, tmp_path):
    port, test_config = echo_server

    from tests import uat_runner

    script = iter(["hello yes speaking", f"nothing else {HANGUP_TOKEN}"])

    async def scripted_debtor(client, config, persona, transcript):
        return next(script, HANGUP_TOKEN)

    monkeypatch.setattr(uat_runner, "_simulate_debtor", scripted_debtor)
    monkeypatch.setattr(uat_runner, "load_config", lambda **kw: test_config)
    monkeypatch.setenv("STORE_DB_PATH", str(tmp_path / "uat-smoke.db"))

    exit_code = await uat_runner.run_uat(
        "pydantic-ai", sessions=1, base_url=f"http://127.0.0.1:{port}/v1"
    )
    # The echo backend is non-compliant: the suite must FAIL, not crash.
    assert exit_code == 1


async def test_run_uat_survives_dead_backend(test_config, monkeypatch, tmp_path):
    from tests import uat_runner

    async def never_called(client, config, persona, transcript):  # pragma: no cover
        raise AssertionError("simulator must not be reached when transport fails")

    monkeypatch.setattr(uat_runner, "_simulate_debtor", never_called)
    monkeypatch.setattr(uat_runner, "load_config", lambda **kw: test_config)
    monkeypatch.setenv("STORE_DB_PATH", str(tmp_path / "uat-dead.db"))

    port = _free_port()  # nothing listens here
    exit_code = await uat_runner.run_uat(
        "pydantic-ai", sessions=2, base_url=f"http://127.0.0.1:{port}/v1"
    )
    assert exit_code == 1  # reported as failures, no traceback escape
