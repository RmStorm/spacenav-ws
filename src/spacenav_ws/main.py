import asyncio
import logging
import os
import struct
from pathlib import Path

import typer
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, HTMLResponse
from pydantic import BaseModel
from rich.logging import RichHandler

from spacenav_ws.controller import BUTTON_ACTIONS, ControllerConfig, create_mouse_controller, get_config_path
from spacenav_ws.spacenav import from_message, get_async_spacenav_socket_reader
from spacenav_ws.wamp import WampSession

# TODO: This handler isn't used for the uvicorn logs and I can't be bothered finding the magic logging incantations to make it so.
logging.basicConfig(level="INFO", format="%(message)s", datefmt="[%X]", handlers=[RichHandler()])

ORIGINS = [
    "https://127.51.68.120",
    "https://127.51.68.120:8181",
    "https://3dconnexion.com",
    "https://cad.onshape.com",
]

CERT_FILE = Path(__file__).parent / "certs" / "ip.crt"
KEY_FILE = Path(__file__).parent / "certs" / "ip.key"
UI_FILE = Path(__file__).parent / "ui.html"

cli = typer.Typer()
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "PUT", "POST", "OPTIONS"], allow_headers=["*"])

live_config = ControllerConfig.load()


class ConfigUpdate(BaseModel):
    """Request payload for updating tunable SpaceMouse parameters."""

    sensitivity: float | None = None
    rot_sensitivity: float | None = None
    rot_per_axis: bool | None = None
    pitch_sensitivity: float | None = None
    yaw_sensitivity: float | None = None
    roll_sensitivity: float | None = None
    pan_sensitivity: float | None = None
    pan_per_axis: bool | None = None
    pan_x_sensitivity: float | None = None
    pan_y_sensitivity: float | None = None
    zoom_sensitivity: float | None = None
    deadzone: int | None = None
    exponent: float | None = None
    fps: int | None = None
    button_mappings: dict[str, str] | None = None


@app.get("/3dconnexion/nlproxy")
async def get_info():
    """HTTP info endpoint for the 3Dconnexion client. Returns which port the WAMP bridge will use and its version."""
    return {"port": int(os.getenv("SPACENAV_PORT", "8181")), "version": "1.4.8.21486"}


@app.get("/")
def homepage():
    """Serve the interactive SpaceMouse tuning UI and live event stream."""
    return HTMLResponse(
        content=UI_FILE.read_text(encoding="utf-8"),
        status_code=200,
        headers={"Cache-Control": "no-store"},
    )


@app.get("/config")
def get_config():
    """Return the active SpaceMouse configuration, defaults, and persisted file path."""
    return {
        "config": live_config.to_dict(),
        "defaults": ControllerConfig().to_dict(),
        "button_actions": list(BUTTON_ACTIONS),
        "config_path": str(get_config_path()),
    }


@app.put("/config")
def update_config(payload: ConfigUpdate):
    """Update the active SpaceMouse configuration in place and persist it to disk."""
    try:
        live_config.update(payload.model_dump(exclude_none=True))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    saved_path = live_config.save()
    return {"config": live_config.to_dict(), "config_path": str(saved_path)}


@app.post("/config/reset")
def reset_config():
    """Reset the active SpaceMouse configuration to defaults and persist it to disk."""
    live_config.update(ControllerConfig().to_dict())
    saved_path = live_config.save()
    return {"config": live_config.to_dict(), "config_path": str(saved_path)}


async def get_mouse_event_generator():
    """Yield SpaceMouse motion and button events formatted as Server-Sent Events (SSE)."""
    reader, writer = await get_async_spacenav_socket_reader()
    try:
        while True:
            try:
                mouse_event = await reader.readexactly(32)
            except asyncio.IncompleteReadError:
                return
            nums = struct.unpack("iiiiiiii", mouse_event)
            event_data = from_message(list(nums))
            yield f"data: {event_data}\n\n"  # <- SSE format
    finally:
        writer.close()
        await writer.wait_closed()


@app.get("/events")
async def event_stream():
    """Stream mouse motion data"""
    return StreamingResponse(get_mouse_event_generator(), media_type="text/event-stream")


@app.websocket("/")
async def nlproxy(ws: WebSocket):
    """This is the websocket that webapplications should connect to for mouse data"""
    wamp_session = WampSession(ws)
    spacenav_reader, spacenav_writer = await get_async_spacenav_socket_reader()
    try:
        ctrl = await create_mouse_controller(wamp_session, spacenav_reader, config=live_config)
        async with asyncio.TaskGroup() as tg:
            tg.create_task(ctrl.start_mouse_event_stream(), name="mouse")
            tg.create_task(ctrl.wamp_state_handler.start_wamp_message_stream(), name="wamp")
    except* WebSocketDisconnect:
        logging.info("Browser WebSocket client disconnected")
    finally:
        spacenav_writer.close()
        await spacenav_writer.wait_closed()


@cli.command()
def serve(
    host: str = "127.51.68.120",
    port: int = 8181,
    hot_reload: bool = False,
    ssl_certfile: Path = CERT_FILE,
    ssl_keyfile: Path = KEY_FILE,
    sensitivity: float | None = None,
    rot_sensitivity: float | None = None,
    pitch_sensitivity: float | None = None,
    yaw_sensitivity: float | None = None,
    roll_sensitivity: float | None = None,
    pan_sensitivity: float | None = None,
    pan_x_sensitivity: float | None = None,
    pan_y_sensitivity: float | None = None,
    zoom_sensitivity: float | None = None,
    deadzone: int | None = None,
    exponent: float | None = None,
    fps: int | None = None,
):
    """Start the server that sends spacenav to browser based applications like onshape"""
    os.environ["SPACENAV_PORT"] = str(port)
    cli_overrides = {
        "SPACENAV_SENSITIVITY": sensitivity,
        "SPACENAV_ROT_SENSITIVITY": rot_sensitivity,
        "SPACENAV_ROT_PER_AXIS": True if any(v is not None for v in (pitch_sensitivity, yaw_sensitivity, roll_sensitivity)) else None,
        "SPACENAV_PITCH_SENSITIVITY": pitch_sensitivity,
        "SPACENAV_YAW_SENSITIVITY": yaw_sensitivity,
        "SPACENAV_ROLL_SENSITIVITY": roll_sensitivity,
        "SPACENAV_PAN_SENSITIVITY": pan_sensitivity,
        "SPACENAV_PAN_PER_AXIS": True if any(v is not None for v in (pan_x_sensitivity, pan_y_sensitivity)) else None,
        "SPACENAV_PAN_X_SENSITIVITY": pan_x_sensitivity,
        "SPACENAV_PAN_Y_SENSITIVITY": pan_y_sensitivity,
        "SPACENAV_ZOOM_SENSITIVITY": zoom_sensitivity,
        "SPACENAV_DEADZONE": deadzone,
        "SPACENAV_EXPONENT": exponent,
        "SPACENAV_FPS": fps,
    }
    for env_var, val in cli_overrides.items():
        if val is not None:
            os.environ[env_var] = str(val)
    live_config.update(ControllerConfig.load().to_dict())
    if ssl_certfile == CERT_FILE:
        logging.warning(f"Navigate to: https://{host}:{port} You should be prompted to add the cert as an exception to your browser!!")
    uvicorn.run(
        "spacenav_ws.main:app",
        host=host,
        port=port,
        ws="auto",
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        log_level="info",
        reload=hot_reload,
    )


@cli.command()
def read_mouse():
    """This echos the output from the spacenav socket, usefull for checking if things are working under the hood"""

    async def read_mouse_stream():
        logging.info("Start moving your mouse!")
        async for event in get_mouse_event_generator():
            logging.info(event.strip())

    try:
        asyncio.run(read_mouse_stream())
    except ConnectionError:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    cli()
