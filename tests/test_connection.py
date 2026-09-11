import asyncio
import json

import pytest

from cdp_automation.cdp.connection import CDPConnection
from cdp_automation.cdp.errors import CDPConnectionError, CDPError, CDPTimeoutError

_CLOSE = object()


class FakeWebSocket:
    def __init__(self) -> None:
        self.sent: asyncio.Queue[dict] = asyncio.Queue()
        self.incoming: asyncio.Queue[object] = asyncio.Queue()
        self.closed = False

    async def send(self, message: str) -> None:
        await self.sent.put(json.loads(message))

    async def recv(self) -> str:
        value = await self.incoming.get()
        if value is _CLOSE:
            raise ConnectionError("socket lost")
        return json.dumps(value)

    async def close(self) -> None:
        self.closed = True
        await self.incoming.put(_CLOSE)

    async def response(self, message: dict) -> None:
        await self.incoming.put(message)


@pytest.fixture
async def connection():
    ws = FakeWebSocket()
    connection = CDPConnection(ws, default_timeout=100)
    connection.start()
    yield connection, ws
    await connection.close()


@pytest.mark.asyncio
async def test_request_response(connection):
    cdp, ws = connection
    task = asyncio.create_task(cdp.send("Target.getTargets"))
    request = await ws.sent.get()
    await ws.response({"id": request["id"], "result": {"targetInfos": []}})
    assert await task == {"targetInfos": []}


@pytest.mark.asyncio
async def test_out_of_order_responses(connection):
    cdp, ws = connection
    tasks = [asyncio.create_task(cdp.send(f"Test.{number}")) for number in range(3)]
    requests = [await ws.sent.get() for _ in range(3)]
    for index in (2, 0, 1):
        await ws.response({"id": requests[index]["id"], "result": {"value": index}})
    assert await asyncio.gather(*tasks) == [{"value": 0}, {"value": 1}, {"value": 2}]


@pytest.mark.asyncio
async def test_error_response(connection):
    cdp, ws = connection
    task = asyncio.create_task(cdp.send("Bad.command"))
    request = await ws.sent.get()
    await ws.response({"id": request["id"], "error": {"code": -32000, "message": "bad command"}})
    with pytest.raises(CDPError) as error:
        await task
    assert error.value.code == -32000
    assert error.value.method == "Bad.command"


@pytest.mark.asyncio
async def test_timeout(connection):
    cdp, _ = connection
    with pytest.raises(CDPTimeoutError):
        await cdp.send("Never.responds", timeout=10)


@pytest.mark.asyncio
async def test_disconnect_rejects_pending(connection):
    cdp, ws = connection
    task = asyncio.create_task(cdp.send("Pending.command"))
    await ws.sent.get()
    await ws.response(_CLOSE)
    with pytest.raises(CDPConnectionError):
        await task


@pytest.mark.asyncio
async def test_event_dispatch(connection):
    cdp, ws = connection
    received = asyncio.Event()
    payload = {}

    def callback(params):
        payload.update(params)
        received.set()

    cdp.on("Target.targetCreated", callback)
    await ws.response({"method": "Target.targetCreated", "params": {"targetInfo": {"targetId": "1"}}})
    await asyncio.wait_for(received.wait(), 0.1)
    assert payload["targetInfo"]["targetId"] == "1"


@pytest.mark.asyncio
async def test_session_command_and_event(connection):
    from cdp_automation.cdp.session import CDPSession

    cdp, ws = connection
    session = CDPSession(cdp, "session-1", "target-1")
    event = asyncio.Event()
    session.on("Page.loadEventFired", lambda params: event.set())
    task = asyncio.create_task(session.send("Runtime.evaluate", {"expression": "1"}))
    request = await ws.sent.get()
    assert request["sessionId"] == "session-1"
    await ws.response({"id": request["id"], "result": {"result": {"value": 1}}})
    assert (await task)["result"]["value"] == 1
    await ws.response({"sessionId": "session-1", "method": "Page.loadEventFired", "params": {}})
    await asyncio.wait_for(event.wait(), 0.1)


@pytest.mark.asyncio
async def test_cancelled_request_is_removed(connection):
    cdp, ws = connection
    task = asyncio.create_task(cdp.send("Cancelled.command"))
    await ws.sent.get()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cdp._pending == {}


@pytest.mark.asyncio
async def test_late_response_after_timeout_is_ignored(connection):
    cdp, ws = connection
    task = asyncio.create_task(cdp.send("Slow.command", timeout=10))
    request = await ws.sent.get()
    with pytest.raises(CDPTimeoutError):
        await task
    await ws.response({"id": request["id"], "result": {"late": True}})
    await asyncio.sleep(0)
    assert cdp._pending == {}


@pytest.mark.asyncio
async def test_session_close_rejects_only_its_requests(connection):
    from cdp_automation.cdp.errors import TargetClosedError
    from cdp_automation.cdp.session import CDPSession

    cdp, ws = connection
    first = CDPSession(cdp, "session-1", "target-1")
    second = CDPSession(cdp, "session-2", "target-2")
    first_task = asyncio.create_task(first.send("Runtime.evaluate"))
    second_task = asyncio.create_task(second.send("Runtime.evaluate"))
    requests = [await ws.sent.get(), await ws.sent.get()]
    first.close()
    with pytest.raises(TargetClosedError):
        await first_task
    second_request = next(item for item in requests if item["sessionId"] == "session-2")
    await ws.response({"id": second_request["id"], "result": {"ok": True}})
    assert await second_task == {"ok": True}
