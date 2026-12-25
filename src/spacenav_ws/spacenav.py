import asyncio
import logging
from dataclasses import dataclass

SPACENAV_SOCKET_PATH = "/var/run/spnav.sock"


async def get_async_spacenav_socket_reader() -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open an async Unix domain socket connection to spacenavd."""
    try:
        return await asyncio.open_unix_connection(SPACENAV_SOCKET_PATH)
    except (FileNotFoundError, ConnectionRefusedError) as exc:
        logging.error("Could not connect to spacenavd at %s: %s", SPACENAV_SOCKET_PATH, exc)
        raise ConnectionError(f"Could not connect to spacenavd at {SPACENAV_SOCKET_PATH}") from exc


@dataclass
class MotionEvent:
    """6-DoF motion packet emitted by spacenavd."""

    x: int
    y: int
    z: int
    pitch: int
    yaw: int
    roll: int
    period: int
    type: str = "mtn"


@dataclass
class ButtonEvent:
    """Button press or release packet emitted by spacenavd."""

    button_id: int
    pressed: bool
    type: str = "btn"


def from_message(message: list[int]) -> MotionEvent | ButtonEvent:
    """Decode an unpacked 8-integer spacenavd packet into a MotionEvent or ButtonEvent."""
    if message[0] == 0:
        return MotionEvent(x=message[1], z=message[2], y=message[3], pitch=message[4], yaw=message[5], roll=message[6], period=message[7])
    return ButtonEvent(button_id=message[1], pressed=message[0] == 1)
