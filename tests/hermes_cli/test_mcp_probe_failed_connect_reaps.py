"""A failed probe connect must not leave the claimed server's run task alive.

``_probe_single_server`` sets ``_connect_server_claim``, which tells ``_connect_server`` that the caller owns
the task on failure (discovery parks or reaps it). The probe never adopts a server, so it has to reap it
itself: otherwise the parked run task keeps self-probing — for an OAuth server, re-POSTing a refresh the
server already rejected — for the life of the MCP loop (the QCellect 401 bursts).

Offline: the server task is a stand-in whose "park timer" only counts ticks; nothing touches the network.
"""

import asyncio
import time

import pytest


class _ParkingServer:
    """Stands in for MCPServerTask: start() launches a self-probing run task, then fails."""

    mode = "raise"
    instances: list = []

    def __init__(self, name):
        self.name = name
        self._task = None
        self._stop = asyncio.Event()
        self.refresh_ticks = 0
        self.shutdowns = 0
        self.initialize_result = None
        _ParkingServer.instances.append(self)

    async def _park(self):
        while not self._stop.is_set():
            self.refresh_ticks += 1  # one rejected refresh POST in the real park timer
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=0.02)
            except asyncio.TimeoutError:
                pass

    async def start(self, config):
        self._task = asyncio.get_running_loop().create_task(self._park())
        await asyncio.sleep(0)
        if _ParkingServer.mode == "raise":
            raise RuntimeError("401 Unauthorized (simulated refresh rejection)")
        await asyncio.sleep(3600)  # "hang": the probe's connect_timeout cancels us

    async def shutdown(self):
        self.shutdowns += 1
        self._stop.set()
        if self._task is not None:
            await self._task


@pytest.fixture
def parking_server(monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    from tools import mcp_tool as core
    from tools import mcp_tool_discovery as discovery

    async def _no_secret_scope():
        return None

    _ParkingServer.instances = []
    monkeypatch.setattr(core, "MCPServerTask", _ParkingServer)
    monkeypatch.setattr(discovery, "_install_owner_secret_scope", _no_secret_scope)
    return _ParkingServer


@pytest.mark.parametrize("mode,expected", [("raise", RuntimeError), ("hang", TimeoutError)])
def test_failed_probe_reaps_claimed_server(parking_server, mode, expected):
    import hermes_cli.mcp_config as mc

    parking_server.mode = mode
    with pytest.raises(expected):
        mc._probe_single_server("qcellect-like", {"url": "https://mcp.example.test/mcp", "auth": "oauth"},
                                connect_timeout=0.3)

    assert len(parking_server.instances) == 1
    server = parking_server.instances[0]
    assert server.shutdowns == 1, "the probe must shut down the server it claimed"
    assert server._task is not None and server._task.done(), "no residual run task"
    ticks = server.refresh_ticks
    time.sleep(0.2)
    assert server.refresh_ticks == ticks, "the park timer kept firing after the probe returned"
