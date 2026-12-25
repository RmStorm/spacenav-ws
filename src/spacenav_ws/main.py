import asyncio
import logging
import os
import struct
from pathlib import Path

import typer
import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse, HTMLResponse
from rich.logging import RichHandler

from spacenav_ws.controller import ControllerConfig, create_mouse_controller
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

cli = typer.Typer()
app = FastAPI()
app.add_middleware(CORSMiddleware, allow_origins=ORIGINS, allow_methods=["GET", "OPTIONS"], allow_headers=["*"])


@app.get("/3dconnexion/nlproxy")
async def get_info():
    """HTTP info endpoint for the 3Dconnexion client. Returns which port the WAMP bridge will use and its version."""
    return {"port": int(os.getenv("SPACENAV_PORT", "8181")), "version": "1.4.8.21486"}


@app.get("/")
def homepage():
    """Tiny bit of HTML that displays mouse movement data"""
    html = """
    <html>
        <body>
            <h1>Mouse Stream</h1>
            <p>Move your spacemouse and motion data should appear here!</p>
            <pre id="output"></pre>
            <script>
                const evtSource = new EventSource("/events");
                const maxLines = 30;
                const lines = [];

                evtSource.onmessage = function(event) {
                    lines.push(event.data);
                    if (lines.length > maxLines) {lines.shift()}
                    document.getElementById("output").textContent = lines.join("\\n");
                };
            </script>
        </body>
    </html>
    """
    return HTMLResponse(content=html, status_code=200)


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
        ctrl = await create_mouse_controller(wamp_session, spacenav_reader)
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
    sensitivity: float = ControllerConfig.sensitivity,
    rot_sensitivity: float = ControllerConfig.rot_sensitivity,
    pan_sensitivity: float = ControllerConfig.pan_sensitivity,
    zoom_sensitivity: float = ControllerConfig.zoom_sensitivity,
    deadzone: int = ControllerConfig.deadzone,
    exponent: float = ControllerConfig.exponent,
    fps: int = ControllerConfig.fps,
):
    """Start the server that sends spacenav to browser based applications like onshape"""
    os.environ["SPACENAV_PORT"] = str(port)
    os.environ["SPACENAV_SENSITIVITY"] = str(sensitivity)
    os.environ["SPACENAV_ROT_SENSITIVITY"] = str(rot_sensitivity)
    os.environ["SPACENAV_PAN_SENSITIVITY"] = str(pan_sensitivity)
    os.environ["SPACENAV_ZOOM_SENSITIVITY"] = str(zoom_sensitivity)
    os.environ["SPACENAV_DEADZONE"] = str(deadzone)
    os.environ["SPACENAV_EXPONENT"] = str(exponent)
    os.environ["SPACENAV_FPS"] = str(fps)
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
