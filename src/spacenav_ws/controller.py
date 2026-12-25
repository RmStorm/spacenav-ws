import asyncio
import json
import logging
import math
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from scipy.spatial import transform

from spacenav_ws.spacenav import MotionEvent, ButtonEvent, from_message
from spacenav_ws.wamp import WampSession, Prefix, Call, Subscribe, CallResult

SPACENAV_MAX_AXIS = 350.0
BUTTON_ACTIONS = ("fit_front", "fit_iso", "fit", "toggle_rotation_lock", "toggle_dominant", "none")
DEFAULT_BUTTON_MAPPINGS: dict[str, str] = {"0": "fit_front", "1": "toggle_rotation_lock"}
TUNABLE_FIELDS = (
    "sensitivity",
    "rot_sensitivity",
    "rot_per_axis",
    "pitch_sensitivity",
    "yaw_sensitivity",
    "roll_sensitivity",
    "pan_sensitivity",
    "pan_per_axis",
    "pan_x_sensitivity",
    "pan_y_sensitivity",
    "zoom_sensitivity",
    "deadzone",
    "exponent",
    "fps",
    "button_mappings",
)


def get_config_path() -> Path:
    """Return the path to the persisted JSON configuration file."""
    override = os.getenv("SPACENAV_CONFIG_PATH")
    if override:
        return Path(override)
    xdg_config = os.getenv("XDG_CONFIG_HOME")
    base = Path(xdg_config) if xdg_config else Path.home() / ".config"
    return base / "spacenav-ws" / "config.json"


@dataclass
class ControllerConfig:
    """Tunable motion parameters for the SpaceMouse controller."""

    sensitivity: float = 1.0
    rot_sensitivity: float = 1.0
    rot_per_axis: bool = False
    pitch_sensitivity: float = 1.0
    yaw_sensitivity: float = 1.0
    roll_sensitivity: float = 1.0
    pan_sensitivity: float = 1.0
    pan_per_axis: bool = False
    pan_x_sensitivity: float = 1.0
    pan_y_sensitivity: float = 1.0
    zoom_sensitivity: float = 1.0
    deadzone: int = 15
    exponent: float = 2.3
    fps: int = 60
    button_mappings: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_BUTTON_MAPPINGS))
    idle_timeout_s: float = 0.12

    # Base rates at full puck deflection (1.0) with sensitivity=1.0
    base_rot_deg_per_sec: float = 240.0
    base_pan_screens_per_sec: float = 1.8
    base_zoom_rate_per_sec: float = 3.0

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary of user-tunable parameters."""
        return {
            field_name: dict(getattr(self, field_name)) if field_name == "button_mappings" else getattr(self, field_name)
            for field_name in TUNABLE_FIELDS
        }

    def update(self, values: dict[str, Any]) -> None:
        """Validate and apply partial parameter updates in place."""
        for key, raw_val in values.items():
            if key not in TUNABLE_FIELDS or raw_val is None:
                continue
            if key == "button_mappings":
                if not isinstance(raw_val, dict):
                    raise ValueError("button_mappings must be a dict mapping button IDs to action names")
                validated: dict[str, str] = {}
                for btn_id, action in raw_val.items():
                    action_str = str(action)
                    if action_str not in BUTTON_ACTIONS:
                        raise ValueError(f"Unknown button action {action_str!r}; expected one of {BUTTON_ACTIONS}")
                    validated[str(btn_id)] = action_str
                self.button_mappings = validated
            elif key in ("rot_per_axis", "pan_per_axis"):
                if isinstance(raw_val, str):
                    val = raw_val.strip().lower() in ("1", "true", "yes", "on")
                else:
                    val = bool(raw_val)
                setattr(self, key, val)
            elif key in ("deadzone", "fps"):
                val = int(raw_val)
                if key == "deadzone" and not (0 <= val < int(SPACENAV_MAX_AXIS)):
                    raise ValueError(f"deadzone must be in [0, {int(SPACENAV_MAX_AXIS) - 1}]")
                if key == "fps" and not (1 <= val <= 240):
                    raise ValueError("fps must be in [1, 240]")
                setattr(self, key, val)
            else:
                val = float(raw_val)
                allow_zero = key in ("pitch_sensitivity", "yaw_sensitivity", "roll_sensitivity", "pan_x_sensitivity", "pan_y_sensitivity")
                min_ok = val >= 0.0 if allow_zero else val > 0.0
                if not math.isfinite(val) or not min_ok:
                    raise ValueError(f"{key} must be a valid finite number")
                setattr(self, key, val)

    def save(self, path: Path | None = None) -> Path:
        """Persist tunable parameters to disk as JSON and return the written path."""
        target = path or get_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        return target

    @classmethod
    def from_env(cls) -> "ControllerConfig":
        """Build a ControllerConfig from defaults overlaid with SPACENAV_* environment variables."""
        cfg = cls()
        env_map = {
            "SPACENAV_SENSITIVITY": "sensitivity",
            "SPACENAV_ROT_SENSITIVITY": "rot_sensitivity",
            "SPACENAV_ROT_PER_AXIS": "rot_per_axis",
            "SPACENAV_PITCH_SENSITIVITY": "pitch_sensitivity",
            "SPACENAV_YAW_SENSITIVITY": "yaw_sensitivity",
            "SPACENAV_ROLL_SENSITIVITY": "roll_sensitivity",
            "SPACENAV_PAN_SENSITIVITY": "pan_sensitivity",
            "SPACENAV_PAN_PER_AXIS": "pan_per_axis",
            "SPACENAV_PAN_X_SENSITIVITY": "pan_x_sensitivity",
            "SPACENAV_PAN_Y_SENSITIVITY": "pan_y_sensitivity",
            "SPACENAV_ZOOM_SENSITIVITY": "zoom_sensitivity",
            "SPACENAV_DEADZONE": "deadzone",
            "SPACENAV_EXPONENT": "exponent",
            "SPACENAV_FPS": "fps",
        }
        overrides = {field: os.getenv(env_var) for env_var, field in env_map.items() if os.getenv(env_var) is not None}
        cfg.update(overrides)
        return cfg

    @classmethod
    def load(cls, path: Path | None = None) -> "ControllerConfig":
        """Load config with precedence: defaults < saved JSON file < SPACENAV_* env vars."""
        cfg = cls()
        target = path or get_config_path()
        if target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cfg.update(data)
            except (OSError, ValueError) as exc:
                logging.warning("Ignoring invalid config file %s: %s", target, exc)

        env_cfg = cls.from_env()
        env_map = {
            "SPACENAV_SENSITIVITY": "sensitivity",
            "SPACENAV_ROT_SENSITIVITY": "rot_sensitivity",
            "SPACENAV_ROT_PER_AXIS": "rot_per_axis",
            "SPACENAV_PITCH_SENSITIVITY": "pitch_sensitivity",
            "SPACENAV_YAW_SENSITIVITY": "yaw_sensitivity",
            "SPACENAV_ROLL_SENSITIVITY": "roll_sensitivity",
            "SPACENAV_PAN_SENSITIVITY": "pan_sensitivity",
            "SPACENAV_PAN_PER_AXIS": "pan_per_axis",
            "SPACENAV_PAN_X_SENSITIVITY": "pan_x_sensitivity",
            "SPACENAV_PAN_Y_SENSITIVITY": "pan_y_sensitivity",
            "SPACENAV_ZOOM_SENSITIVITY": "zoom_sensitivity",
            "SPACENAV_DEADZONE": "deadzone",
            "SPACENAV_EXPONENT": "exponent",
            "SPACENAV_FPS": "fps",
        }
        for env_var, field in env_map.items():
            if os.getenv(env_var) is not None:
                setattr(cfg, field, getattr(env_cfg, field))
        return cfg


def shape_axis(raw: int, deadzone: int, exponent: float) -> float:
    """Apply deadzone, normalize to [-1, 1], and apply a non-linear response curve."""
    mag = abs(raw)
    if mag <= deadzone:
        return 0.0
    norm = min((mag - deadzone) / max(SPACENAV_MAX_AXIS - deadzone, 1.0), 1.0)
    curved = norm**exponent
    return curved if raw > 0 else -curved


def orthonormalize(mat3: np.ndarray) -> np.ndarray:
    """Project a 3x3 matrix onto the nearest proper rotation matrix in SO(3)."""
    U, _, Vt = np.linalg.svd(mat3)
    R = U @ Vt
    if np.linalg.det(R) < 0:
        U[:, -1] *= -1
        R = U @ Vt
    return R


class Mouse3d:
    """Placeholder representation for a connected 3D mouse device."""

    def __init__(self):
        """Initialize the mouse device with a default identifier."""
        self.id = "mouse0"


class Controller:
    """Manage shared state and event streaming between a local 3D mouse and a remote client."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        mouse: Mouse3d,
        wamp_state_handler: WampSession,
        client_metadata: dict,
        config: ControllerConfig | None = None,
    ):
        """Initialize the controller, register WAMP handlers, and prepare motion state."""
        self.id = "controller0"
        self.mouse = mouse
        self.client_metadata = client_metadata
        self.reader = reader
        self.wamp_state_handler = wamp_state_handler
        self.config = config or ControllerConfig.from_env()

        self.wamp_state_handler.wamp.subscribe_handlers[self.controller_uri] = self.subscribe
        self.wamp_state_handler.wamp.call_handlers["wss://127.51.68.120/3dconnexion#update"] = self.client_update

        self.subscribed = False
        self.focus = False

        # Decoupled input state (updated continuously by reader task, consumed at 60 Hz by driver task)
        self._latest_motion: MotionEvent | None = None
        self._last_motion_time: float = 0.0
        self._button_queue: asyncio.Queue[ButtonEvent] = asyncio.Queue()
        self._unsupported_props: set[str] = set()
        self._reader_closed = asyncio.Event()

        # Active motion-gesture state (fetched once on motion start, integrated locally at 60 Hz)
        self._in_motion: bool = False
        self._tx_id: int = 0
        self._rotation_locked: bool = False
        self._dominant_mode: bool = False
        self._curr_affine: np.ndarray | None = None
        self._perspective: bool = False
        self._rotatable: bool = True
        self._view_extents: list[float] | None = None
        self._pivot: np.ndarray = np.zeros(3, dtype=np.float32)
        self._model_diag: float = 1.0

    async def subscribe(self, msg: Subscribe):
        """When a subscription request for self.controller_uri comes in we start broadcasting!"""
        logging.info("handling subscribe %s", msg)
        self.subscribed = True
        self.focus = True

    async def client_update(self, controller_id: str, args: dict[str, Any]):
        """Handle state updates (such as window focus changes) pushed by the browser client."""
        logging.debug("Got update for '%s': %s", controller_id, args)
        if (focus := args.get("focus")) is not None:
            self.focus = focus

    @property
    def controller_uri(self) -> str:
        """Return the WAMP topic URI identifying this 3D controller instance."""
        return f"wss://127.51.68.120/3dconnexion3dcontroller/{self.id}"

    async def remote_write(self, *args: Any):
        """Write a property value to the browser client via WAMP self:update RPC."""
        return await self.wamp_state_handler.client_rpc(self.controller_uri, "self:update", *args)

    async def remote_read(self, *args: Any):
        """Read a property value from the browser client via WAMP self:read RPC."""
        return await self.wamp_state_handler.client_rpc(self.controller_uri, "self:read", *args)

    async def remote_read_optional(self, prop: str, default: Any = None) -> Any:
        """Read a client property, caching as unsupported only on unknown-property errors."""
        if prop in self._unsupported_props:
            return default
        try:
            return await self.remote_read(prop)
        except ValueError as exc:
            if "unknown property" in str(exc).lower():
                self._unsupported_props.add(prop)
                logging.info("Client does not support read property '%s'; using default %r", prop, default)
            else:
                logging.debug("Optional read '%s' failed (%s); using default %r", prop, exc, default)
            return default

    async def remote_write_optional(self, prop: str, value: Any) -> bool:
        """Write a client property, caching as unsupported only on unknown-property errors."""
        key = f"write:{prop}"
        if key in self._unsupported_props:
            return False
        try:
            await self.remote_write(prop, value)
            return True
        except ValueError as exc:
            if "unknown property" in str(exc).lower():
                self._unsupported_props.add(key)
                logging.info("Client does not support write property '%s'", prop)
            else:
                logging.debug("Optional write '%s' failed (%s)", prop, exc)
            return False

    async def start_mouse_event_stream(self):
        """Run the non-blocking spacenav socket reader and the 60 Hz client driver loop concurrently."""
        logging.info(
            "Starting mouse stream (fps=%d, sens=%.2f, deadzone=%d, exp=%.2f)",
            self.config.fps,
            self.config.sensitivity,
            self.config.deadzone,
            self.config.exponent,
        )
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._read_spacenav_loop(), name="spacenav-reader")
            tg.create_task(self._drive_client_loop(), name="client-driver")

    async def _read_spacenav_loop(self):
        """Continuously drain 32-byte packets from spacenavd so the Unix socket buffer never backs up."""
        loop = asyncio.get_running_loop()
        while True:
            try:
                mouse_event = await self.reader.readexactly(32)
            except asyncio.IncompleteReadError:
                logging.warning("spacenavd socket closed")
                self._reader_closed.set()
                return
            nums = struct.unpack("iiiiiiii", mouse_event)
            event = from_message(list(nums))
            if isinstance(event, MotionEvent):
                self._latest_motion = event
                self._last_motion_time = loop.time()
            elif isinstance(event, ButtonEvent) and event.pressed:
                self._button_queue.put_nowait(event)

    def _get_shaped_motion(self, now: float) -> tuple[float, float, float, float, float, float] | None:
        """Return shaped (x, y, z, pitch, yaw, roll) in [-1, 1], or None if puck is at rest."""
        ev = self._latest_motion
        if ev is None or (now - self._last_motion_time) > self.config.idle_timeout_s:
            return None
        dz = self.config.deadzone
        exp = self.config.exponent
        shaped = (
            shape_axis(ev.x, dz, exp),
            shape_axis(ev.y, dz, exp),
            shape_axis(ev.z, dz, exp),
            shape_axis(ev.pitch, dz, exp),
            shape_axis(ev.yaw, dz, exp),
            shape_axis(ev.roll, dz, exp),
        )
        if not any(shaped):
            return None
        return shaped

    async def _drive_client_loop(self):
        """Drive the browser client at a steady frame rate with zero per-frame reads during motion."""
        loop = asyncio.get_running_loop()
        last_tick = loop.time()

        while not self._reader_closed.is_set():
            frame_dt = 1.0 / max(self.config.fps, 1)
            await asyncio.sleep(frame_dt)
            now = loop.time()
            dt = min(now - last_tick, 0.05)
            last_tick = now

            if not (self.focus and self.subscribed):
                if self._in_motion:
                    await self._end_motion()
                continue

            if self.client_metadata.get("name") not in ["Onshape", "WebThreeJS Sample"]:
                continue

            # Handle any button presses (fit view)
            while not self._button_queue.empty():
                btn = self._button_queue.get_nowait()
                if self._in_motion:
                    await self._end_motion()
                await self._handle_button(btn)

            shaped = self._get_shaped_motion(now)
            if shaped is None:
                if self._in_motion:
                    await self._end_motion()
                continue

            if not self._in_motion:
                await self._begin_motion()

            await self._step_motion(shaped, dt)

        if self._in_motion:
            await self._end_motion()

    @staticmethod
    def _extents_center_and_diag(extents: list[float]) -> tuple[np.ndarray, float]:
        """Compute the 3D center point and clamped bounding-box diagonal of a 6-element extents list."""
        min_pt = np.array(extents[0:3], dtype=np.float32)
        max_pt = np.array(extents[3:6], dtype=np.float32)
        center = (min_pt + max_pt) * 0.5
        diag = float(np.linalg.norm(max_pt - min_pt))
        return center, max(diag, 1e-3)

    @staticmethod
    def get_affine_pivot_matrices(pivot: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        """Return (+pivot, -pivot) 4x4 row-vector translation matrices for orbiting around `pivot`."""
        pivot_pos = np.eye(4, dtype=np.float32)
        pivot_pos[3, :3] = pivot
        pivot_neg = np.eye(4, dtype=np.float32)
        pivot_neg[3, :3] = -pivot
        return pivot_pos, pivot_neg

    async def _fit_camera(
        self,
        base_affine: np.ndarray,
        model_extents: list[float],
        perspective: bool,
        view_extents: list[float] | None,
    ) -> None:
        """Center and frame `base_affine` onto `model_extents` while preserving viewport aspect and clip planes."""
        center, model_diag = self._extents_center_and_diag(model_extents)
        half_size = (np.array(model_extents[3:6], dtype=np.float32) - np.array(model_extents[0:3], dtype=np.float32)) * 0.5

        affine = np.array(base_affine, dtype=np.float32, copy=True)
        affine[:3, :3] = orthonormalize(affine[:3, :3]).astype(np.float32)
        back = affine[2, :3]
        affine[3, :3] = center + back * max(model_diag * 1.8, 0.1)

        self._tx_id += 1
        in_tx = await self.remote_write_optional("transaction", self._tx_id)
        if not perspective and view_extents is not None and len(view_extents) >= 6:
            cur_w = abs(view_extents[3] - view_extents[0])
            cur_h = max(abs(view_extents[4] - view_extents[1]), 1e-4)
            aspect = max(cur_w / cur_h, 1e-3)
            proj_w = float(np.dot(np.abs(affine[0, :3]), half_size))
            proj_h = float(np.dot(np.abs(affine[1, :3]), half_size))
            half_h = max(proj_h, proj_w / aspect, 1e-3) * 1.2
            half_w = half_h * aspect
            new_extents = [-half_w, -half_h, view_extents[2], half_w, half_h, view_extents[5]]
            await self.remote_write("view.extents", new_extents)
        await self.remote_write("view.affine", affine.reshape(-1).tolist())
        if in_tx:
            await self.remote_write_optional("transaction", 0)

    @staticmethod
    def _isometric_affine(front_affine: np.ndarray) -> np.ndarray:
        """Build a Top-Right-Front isometric camera orientation matrix relative to `front_affine`."""
        back_local = np.array([1.0, 1.0, 1.0], dtype=np.float64)
        back_local /= np.linalg.norm(back_local)
        right_local = np.cross(np.array([0.0, 1.0, 0.0], dtype=np.float64), back_local)
        right_local /= np.linalg.norm(right_local)
        up_local = np.cross(back_local, right_local)

        iso_local = np.vstack([right_local, up_local, back_local])
        front_rot = orthonormalize(front_affine[:3, :3])
        iso_affine = np.eye(4, dtype=np.float32)
        iso_affine[:3, :3] = (iso_local @ front_rot).astype(np.float32)
        return iso_affine

    async def _handle_button(self, event: ButtonEvent):
        """Execute the configured action for a pressed SpaceMouse hardware button."""
        action = self.config.button_mappings.get(str(event.button_id), "none")
        if action == "none":
            return
        if action == "toggle_rotation_lock":
            self._rotation_locked = not self._rotation_locked
            logging.info("Rotation lock %s", "enabled" if self._rotation_locked else "disabled")
            return
        if action == "toggle_dominant":
            self._dominant_mode = not self._dominant_mode
            logging.info("Dominant-axis mode %s", "enabled" if self._dominant_mode else "disabled")
            return
        if action in ("fit_front", "fit_iso", "fit"):
            affine_prop = "views.front" if action in ("fit_front", "fit_iso") else "view.affine"
            model_extents, perspective, affine_flat, view_extents = await asyncio.gather(
                self.remote_read("model.extents"),
                self.remote_read("view.perspective"),
                self.remote_read(affine_prop),
                self.remote_read_optional("view.extents", None),
            )
            base_affine = np.asarray(affine_flat, dtype=np.float32).reshape(4, 4)
            if action == "fit_iso":
                base_affine = self._isometric_affine(base_affine)
            await self._fit_camera(base_affine, model_extents, bool(perspective), view_extents)

    async def _raycast_pivot(
        self,
        curr_affine: np.ndarray,
        view_extents: list[float] | None,
        model_diag: float,
    ) -> np.ndarray | None:
        """Raycast from the camera along its view direction via NavLib hit.* properties."""
        lookfrom = curr_affine[3, :3].astype(float)
        forward = -curr_affine[2, :3].astype(float)
        norm = float(np.linalg.norm(forward))
        if norm < 1e-6:
            return None
        direction = forward / norm

        if view_extents is not None and len(view_extents) >= 6:
            aperture = max(abs(view_extents[4] - view_extents[1]) * 0.05, 1e-4)
        else:
            aperture = max(model_diag * 0.05, 1e-4)

        results = await asyncio.gather(
            self.remote_write_optional("hit.selectionOnly", False),
            self.remote_write_optional("hit.lookfrom", lookfrom.tolist()),
            self.remote_write_optional("hit.direction", direction.tolist()),
            self.remote_write_optional("hit.aperture", float(aperture)),
        )
        if not (results[1] and results[2]):
            return None

        hit = await self.remote_read_optional("hit.lookat", None)
        if isinstance(hit, (list, tuple)) and len(hit) >= 3 and all(math.isfinite(float(c)) for c in hit[:3]):
            return np.asarray(hit[:3], dtype=np.float32)
        return None

    async def _begin_motion(self):
        """Read scene state once at the start of a motion gesture (matching NavLib behavior)."""
        model_extents, perspective, affine_flat, view_extents, rotatable, selection_empty = await asyncio.gather(
            self.remote_read("model.extents"),
            self.remote_read("view.perspective"),
            self.remote_read("view.affine"),
            self.remote_read_optional("view.extents", None),
            self.remote_read_optional("view.rotatable", True),
            self.remote_read_optional("selection.empty", True),
        )

        curr_affine = np.asarray(affine_flat, dtype=np.float32).reshape(4, 4)
        pivot, model_diag = self._extents_center_and_diag(model_extents)
        pivot_source = "model"

        hit_pivot = await self._raycast_pivot(curr_affine, view_extents, model_diag)
        if hit_pivot is not None:
            pivot = hit_pivot
            pivot_source = "hit"
        elif not selection_empty:
            sel_extents = await self.remote_read_optional("selection.extents", None)
            if sel_extents and len(sel_extents) >= 6:
                pivot, _ = self._extents_center_and_diag(sel_extents)
                pivot_source = "selection"

        logging.debug("Begin motion: pivot=%s (source=%s)", np.round(pivot, 4).tolist(), pivot_source)

        self._curr_affine = curr_affine
        self._perspective = bool(perspective)
        self._rotatable = bool(rotatable)
        self._view_extents = list(view_extents) if view_extents is not None else None
        self._pivot = pivot
        self._model_diag = model_diag
        self._in_motion = True

        await self.remote_write_optional("pivot.position", pivot.tolist())
        await self.remote_write_optional("pivot.visible", True)
        await self.remote_write("motion", True)

    async def _end_motion(self):
        """Finalize motion gesture so Onshape exits interactive motion mode."""
        self._in_motion = False
        self._curr_affine = None
        self._view_extents = None
        await self.remote_write_optional("pivot.visible", False)
        await self.remote_write("motion", False)

    async def _step_motion(self, shaped: tuple[float, float, float, float, float, float], dt: float):
        """Integrate camera transform locally and push only the updated view state."""
        assert self._curr_affine is not None
        if self._dominant_mode:
            max_idx = max(range(6), key=lambda i: abs(shaped[i]))
            shaped = tuple(shaped[i] if i == max_idx else 0.0 for i in range(6))  # type: ignore[assignment]
        sx, sy, sz, spitch, syaw, sroll = shaped
        cfg = self.config

        curr_affine = self._curr_affine
        R_cam = orthonormalize(curr_affine[:3, :3].T)

        # 1) Rotation around pivot (locked when rotation_locked or view.rotatable is False)
        if self._rotatable and not self._rotation_locked and (spitch or syaw or sroll):
            rot_base = cfg.base_rot_deg_per_sec * cfg.sensitivity * dt
            if cfg.rot_per_axis:
                angles = (
                    np.array(
                        [spitch * cfg.pitch_sensitivity, syaw * cfg.yaw_sensitivity, -sroll * cfg.roll_sensitivity],
                        dtype=np.float64,
                    )
                    * rot_base
                )
            else:
                angles = np.array([spitch, syaw, -sroll], dtype=np.float64) * (rot_base * cfg.rot_sensitivity)
            R_delta_cam = transform.Rotation.from_euler("xyz", angles, degrees=True).as_matrix()
            R_world = R_cam @ R_delta_cam @ R_cam.T
            rot_delta = np.eye(4, dtype=np.float32)
            rot_delta[:3, :3] = R_world.astype(np.float32)
            pivot_pos, pivot_neg = self.get_affine_pivot_matrices(self._pivot)
            pivot_rot = pivot_neg @ rot_delta @ pivot_pos
        else:
            pivot_rot = np.eye(4, dtype=np.float32)

        # 2) Scene-scaled translation (pan / perspective dolly)
        pan_x_mult = cfg.pan_x_sensitivity if cfg.pan_per_axis else cfg.pan_sensitivity
        pan_y_mult = cfg.pan_y_sensitivity if cfg.pan_per_axis else cfg.pan_sensitivity
        if not self._perspective and self._view_extents is not None:
            view_height = max(abs(self._view_extents[4] - self._view_extents[1]), 1e-4)
            pan_base = view_height * cfg.base_pan_screens_per_sec * cfg.sensitivity * dt
            # In orthographic mode, zoom is handled via view.extents so Z-translation is 0
            trans_vec = np.array([-sx * pan_x_mult, -sz * pan_y_mult, 0.0], dtype=np.float32) * pan_base
        else:
            cam_dist = float(np.linalg.norm(curr_affine[3, :3] - self._pivot))
            scale_ref = max(cam_dist, self._model_diag * 0.05, 1e-3)
            pan_base = scale_ref * cfg.base_pan_screens_per_sec * cfg.sensitivity * dt
            zoom_dist = scale_ref * cfg.base_pan_screens_per_sec * cfg.sensitivity * cfg.zoom_sensitivity * dt
            trans_vec = np.array(
                [-sx * pan_base * pan_x_mult, -sz * pan_base * pan_y_mult, sy * zoom_dist],
                dtype=np.float32,
            )

        trans_delta = np.eye(4, dtype=np.float32)
        trans_delta[3, :3] = trans_vec

        # 3) Apply transform and keep rotation block orthonormal
        new_affine = trans_delta @ curr_affine @ pivot_rot
        new_affine[:3, :3] = orthonormalize(new_affine[:3, :3]).astype(np.float32)
        self._curr_affine = new_affine

        # 4) Write back updated view inside a NavLib transaction (so Onshape commits & renders each frame)
        self._tx_id += 1
        in_tx = await self.remote_write_optional("transaction", self._tx_id)

        if not self._perspective and self._view_extents is not None and sy != 0.0:
            zoom_factor = math.exp(sy * cfg.base_zoom_rate_per_sec * cfg.sensitivity * cfg.zoom_sensitivity * dt)
            ext = self._view_extents
            self._view_extents = [
                ext[0] * zoom_factor,
                ext[1] * zoom_factor,
                ext[2],
                ext[3] * zoom_factor,
                ext[4] * zoom_factor,
                ext[5],
            ]
            await self.remote_write("view.extents", self._view_extents)

        await self.remote_write("view.affine", new_affine.reshape(-1).tolist())

        if in_tx:
            await self.remote_write_optional("transaction", 0)


async def create_mouse_controller(
    wamp_state_handler: WampSession,
    spacenav_reader: asyncio.StreamReader,
    config: ControllerConfig | None = None,
) -> Controller:
    """
    This takes in an active websocket wrapped in a wampsession, it consumes the first couple of messages that form a sort of pseudo handshake..
    When all is said is done it returns an active controller!
    """
    await wamp_state_handler.wamp.begin()
    # The first three messages are typically prefix setters!
    msg = await wamp_state_handler.wamp.next_message()
    while isinstance(msg, Prefix):
        await wamp_state_handler.wamp.run_message_handler(msg)
        msg = await wamp_state_handler.wamp.next_message()

    # The first call after the prefixes must be 'create mouse'
    assert isinstance(msg, Call)
    assert msg.proc_uri == "3dx_rpc:create" and msg.args[0] == "3dconnexion:3dmouse"
    mouse = Mouse3d()  # There is really no point to this lol
    logging.info(f'Created 3d mouse "{mouse.id}" for version {msg.args[1]}')
    await wamp_state_handler.wamp.send_message(CallResult(msg.call_id, {"connexion": mouse.id}))

    # And the second call after the prefixes must be 'create controller'
    msg = await wamp_state_handler.wamp.next_message()
    assert isinstance(msg, Call)
    assert msg.proc_uri == "3dx_rpc:create" and msg.args[0] == "3dconnexion:3dcontroller" and msg.args[1] == mouse.id
    metadata = msg.args[2]
    controller = Controller(spacenav_reader, mouse, wamp_state_handler, metadata, config=config)
    logging.info(f'Created controller "{controller.id}" for mouse "{mouse.id}", for client "{metadata["name"]}", version "{metadata["version"]}"')

    await wamp_state_handler.wamp.send_message(CallResult(msg.call_id, {"instance": controller.id}))
    return controller
