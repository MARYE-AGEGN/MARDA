import asyncio
from datetime import datetime, timezone

from anyio import create_task_group
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from backend.security.origin import is_allowed_local_origin


router = APIRouter()


@router.websocket("/api/v1/events")
async def events(websocket: WebSocket) -> None:
    settings = websocket.app.state.settings
    session_id = websocket.cookies.get("marda_session")
    if (
        session_id is None
        or not is_allowed_local_origin(websocket.headers.get("origin"), settings.port)
        or not websocket.app.state.session_manager.is_authenticated(session_id)
    ):
        await websocket.close(code=1008)
        return

    database_ready = websocket.app.state.database.check()
    queue = websocket.app.state.event_broker.subscribe(session_id)
    await websocket.accept()
    await websocket.send_json(
        {
            "event_id": "0",
            "sequence": 0,
            "task_id": None,
            "type": "service.status",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": {
                "status": "ready" if database_ready else "degraded",
                "stage": "stage2",
                "database": "ready" if database_ready else "unavailable",
                "provider": websocket.app.state.settings.ai_provider,
            },
        }
    )

    try:
        outgoing: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        async with create_task_group() as task_group:

            async def pump_events() -> None:
                while True:
                    await outgoing.put(await queue.get())

            async def send_events() -> None:
                while True:
                    try:
                        await websocket.send_json(await outgoing.get())
                    except WebSocketDisconnect:
                        task_group.cancel_scope.cancel()
                        return

            task_group.start_soon(pump_events)
            task_group.start_soon(send_events)
            try:
                while True:
                    message = await websocket.receive_text()
                    if message == "ping":
                        await outgoing.put(
                            {
                                "event_id": "0",
                                "sequence": 0,
                                "task_id": None,
                                "type": "pong",
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "data": {},
                            }
                        )
                    elif len(message) > 16:
                        await websocket.close(code=1009)
                        task_group.cancel_scope.cancel()
                        break
                    else:
                        await outgoing.put(
                            {
                                "event_id": "0",
                                "sequence": 0,
                                "task_id": None,
                                "type": "protocol.error",
                                "timestamp": datetime.now(timezone.utc).isoformat(),
                                "data": {
                                    "message": "Unsupported WebSocket message."
                                },
                            }
                        )
            except WebSocketDisconnect:
                task_group.cancel_scope.cancel()
    except WebSocketDisconnect:
        pass
    finally:
        websocket.app.state.event_broker.unsubscribe(session_id, queue)
