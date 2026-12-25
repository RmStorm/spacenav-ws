import asyncio
import json
import struct
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi import HTTPException

from spacenav_ws.controller import Controller, ControllerConfig, Mouse3d, orthonormalize, shape_axis
from spacenav_ws.main import ConfigUpdate, get_config, homepage, live_config, reset_config, update_config
from spacenav_ws.spacenav import ButtonEvent, MotionEvent, from_message
from spacenav_ws.wamp import CallError, CallResult, Prefix, WampProtocol, WampSession


class MockWamp:
    def __init__(self):
        self.subscribe_handlers = {}
        self.call_handlers = {}


class MockSession:
    def __init__(self, props: dict | None = None, unsupported_writes: set[str] | None = None):
        self.wamp = MockWamp()
        self.props = {
            "model.extents": [-0.5, -0.5, -0.5, 0.5, 0.5, 0.5],
            "view.perspective": False,
            "view.affine": np.eye(4, dtype=np.float32).reshape(-1).tolist(),
            "view.extents": [-1.0, -0.75, -1000.0, 1.0, 0.75, 1000.0],
            "view.rotatable": True,
            "selection.empty": True,
            "views.front": np.eye(4, dtype=np.float32).reshape(-1).tolist(),
        }
        if props:
            self.props.update(props)
        self.unsupported_writes = set(unsupported_writes or ())
        self.reads: list[str] = []
        self.writes: list[tuple] = []

    async def client_rpc(self, _uri: str, method: str, *args: Any):
        if method == "self:read":
            prop = args[0]
            self.reads.append(prop)
            if prop not in self.props or self.props[prop] is KeyError:
                raise ValueError(("self:read#generic", f"{prop} unknown property"))
            return self.props[prop]
        if method == "self:update":
            prop = args[0]
            if prop in self.unsupported_writes:
                raise ValueError(("self:update#generic", f"{prop} unknown property"))
            self.writes.append(args)
            return None
        raise AssertionError(f"Unexpected method: {method}")


def _make_controller(sess: MockSession, cfg: ControllerConfig | None = None) -> tuple[Controller, asyncio.StreamReader]:
    reader = asyncio.StreamReader()
    ctrl = Controller(
        reader,
        Mouse3d(),
        sess,
        {"name": "Onshape", "version": "1.0"},
        config=cfg or ControllerConfig(fps=100, idle_timeout_s=0.05),
    )
    ctrl.subscribed = True
    ctrl.focus = True
    return ctrl, reader


def _pack_motion(x: int = 0, y: int = 0, z: int = 0, pitch: int = 0, yaw: int = 0, roll: int = 0, period: int = 16) -> bytes:
    # Note: spacenav.from_message maps (msg[1], msg[2], msg[3]) -> (x, z, y)
    return struct.pack("iiiiiiii", 0, x, z, y, pitch, yaw, roll, period)


def _pack_button(button_id: int, pressed: bool) -> bytes:
    return struct.pack("iiiiiiii", 1 if pressed else 2, button_id, 0, 0, 0, 0, 0, 0)


# --- Pure math / helper tests ---


def test_shape_axis_deadzone_and_bounds():
    assert shape_axis(0, deadzone=15, exponent=2.3) == 0.0
    assert shape_axis(15, deadzone=15, exponent=2.3) == 0.0
    assert shape_axis(-15, deadzone=15, exponent=2.3) == 0.0
    assert shape_axis(350, deadzone=15, exponent=2.3) == pytest.approx(1.0)
    assert shape_axis(-350, deadzone=15, exponent=2.3) == pytest.approx(-1.0)
    # Values above 350 clamp to +/-1.0
    assert shape_axis(500, deadzone=15, exponent=2.3) == pytest.approx(1.0)
    assert shape_axis(-500, deadzone=15, exponent=2.3) == pytest.approx(-1.0)


def test_shape_axis_nonlinear_curve_attenuates_small_inputs():
    small = shape_axis(65, deadzone=15, exponent=2.3)
    mid = shape_axis(182, deadzone=15, exponent=2.3)
    full = shape_axis(350, deadzone=15, exponent=2.3)
    assert 0.0 < small < 0.03
    assert small < mid < full
    assert shape_axis(-65, deadzone=15, exponent=2.3) == pytest.approx(-small)


def test_orthonormalize_proper_rotation():
    noisy = np.eye(3) * 1.07 + np.array([[0.0, 0.02, -0.01], [-0.02, 0.0, 0.03], [0.01, -0.03, 0.0]])
    R = orthonormalize(noisy)
    assert np.allclose(R.T @ R, np.eye(3), atol=1e-6)
    assert np.linalg.det(R) == pytest.approx(1.0, abs=1e-6)

    # Reflection matrix should be corrected to det = +1
    reflected = np.diag([1.0, 1.0, -1.0])
    R_fixed = orthonormalize(reflected)
    assert np.allclose(R_fixed.T @ R_fixed, np.eye(3), atol=1e-6)
    assert np.linalg.det(R_fixed) == pytest.approx(1.0, abs=1e-6)


def test_controller_config_from_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("SPACENAV_SENSITIVITY", "0.75")
    monkeypatch.setenv("SPACENAV_DEADZONE", "25")
    monkeypatch.setenv("SPACENAV_EXPONENT", "2.5")
    monkeypatch.setenv("SPACENAV_FPS", "90")
    cfg = ControllerConfig.from_env()
    assert cfg.sensitivity == pytest.approx(0.75)
    assert cfg.deadzone == 25
    assert cfg.exponent == pytest.approx(2.5)
    assert cfg.fps == 90


def test_spacenav_from_message():
    mtn = from_message([0, 10, 20, 30, 40, 50, 60, 16])
    assert mtn == MotionEvent(x=10, z=20, y=30, pitch=40, yaw=50, roll=60, period=16)

    btn_down = from_message([1, 2, 0, 0, 0, 0, 0, 0])
    assert btn_down == ButtonEvent(button_id=2, pressed=True)

    btn_up = from_message([2, 2, 0, 0, 0, 0, 0, 0])
    assert btn_up == ButtonEvent(button_id=2, pressed=False)


# --- Controller async lifecycle & transform tests ---


def test_motion_lifecycle_single_read_and_transactions():
    async def run():
        sess = MockSession()
        ctrl, reader = _make_controller(sess)
        task = asyncio.create_task(ctrl.start_mouse_event_stream())

        # Burst 25 packets (simulating high-rate spacenavd stream)
        for _ in range(25):
            reader.feed_data(_pack_motion(x=120, y=80, z=40, pitch=90))
        await asyncio.sleep(0.05)

        # Return to rest
        reader.feed_data(_pack_motion())
        await asyncio.sleep(0.04)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Scene read happened once at motion start, not per frame
        assert sess.reads.count("view.affine") == 1
        assert sess.reads.count("model.extents") == 1

        # Motion started and ended cleanly
        motion_writes = [v for k, v in sess.writes if k == "motion"]
        assert motion_writes == [True, False]

        # Every frame was wrapped in transaction=N ... transaction=0
        tx_writes = [v for k, v in sess.writes if k == "transaction"]
        assert len(tx_writes) >= 2
        assert tx_writes[0] == 1
        assert tx_writes[1] == 0
        assert tx_writes[-1] == 0

        # Ortho zoom preserved near/far clip planes
        ext_writes = [v for k, v in sess.writes if k == "view.extents"]
        assert len(ext_writes) >= 1
        assert ext_writes[-1][2] == -1000.0
        assert ext_writes[-1][5] == 1000.0
        assert ext_writes[-1][0] != -1.0

    asyncio.run(run())


def test_unsupported_optional_properties_are_cached():
    async def run():
        sess = MockSession(
            props={"selection.empty": KeyError, "view.rotatable": KeyError},
            unsupported_writes={"transaction"},
        )
        ctrl, _ = _make_controller(sess)

        await ctrl._begin_motion()
        await ctrl._step_motion((0.5, 0.0, 0.0, 0.0, 0.0, 0.0), dt=1 / 60)
        await ctrl._step_motion((0.5, 0.0, 0.0, 0.0, 0.0, 0.0), dt=1 / 60)
        await ctrl._end_motion()

        # Start a second gesture; cached unsupported reads should not be retried
        await ctrl._begin_motion()
        await ctrl._end_motion()

        assert "selection.empty" in ctrl._unsupported_props
        assert "view.rotatable" in ctrl._unsupported_props
        assert "write:transaction" in ctrl._unsupported_props
        assert sess.reads.count("selection.empty") == 1
        assert sess.reads.count("view.rotatable") == 1

    asyncio.run(run())


def test_ortho_pan_scales_with_view_extents():
    async def run():
        # Large view extents (zoomed out: height = 10.0)
        sess_far = MockSession(props={"view.extents": [-5.0, -5.0, -1000.0, 5.0, 5.0, 1000.0]})
        ctrl_far, _ = _make_controller(sess_far)
        await ctrl_far._begin_motion()
        await ctrl_far._step_motion((0.5, 0.0, 0.0, 0.0, 0.0, 0.0), dt=1 / 60)

        # Small view extents (zoomed in 10x: height = 1.0)
        sess_near = MockSession(props={"view.extents": [-0.5, -0.5, -1000.0, 0.5, 0.5, 1000.0]})
        ctrl_near, _ = _make_controller(sess_near)
        await ctrl_near._begin_motion()
        await ctrl_near._step_motion((0.5, 0.0, 0.0, 0.0, 0.0, 0.0), dt=1 / 60)

        dx_far = abs(ctrl_far._curr_affine[3, 0])
        dx_near = abs(ctrl_near._curr_affine[3, 0])
        assert dx_far == pytest.approx(dx_near * 10.0, rel=1e-4)

    asyncio.run(run())


def test_perspective_mode_dollies_and_skips_view_extents_write():
    async def run():
        cam = np.eye(4, dtype=np.float32)
        cam[3, :3] = [0.0, 0.0, 10.0]
        sess = MockSession(props={"view.perspective": True, "view.affine": cam.reshape(-1).tolist()})
        ctrl, _ = _make_controller(sess)

        await ctrl._begin_motion()
        await ctrl._step_motion((0.0, 0.5, 0.0, 0.0, 0.0, 0.0), dt=1 / 60)

        # Z position changed, view.extents was NOT written
        assert ctrl._curr_affine[3, 2] != pytest.approx(10.0)
        assert not any(k == "view.extents" for k, _ in sess.writes)

    asyncio.run(run())


def test_non_rotatable_view_locks_rotation_but_allows_pan():
    async def run():
        sess = MockSession(props={"view.rotatable": False})
        ctrl, _ = _make_controller(sess)

        await ctrl._begin_motion()
        await ctrl._step_motion((0.5, 0.0, 0.0, 0.8, 0.8, 0.8), dt=1 / 60)

        # Rotation block remains identity while X translation occurred
        assert np.allclose(ctrl._curr_affine[:3, :3], np.eye(3), atol=1e-6)
        assert ctrl._curr_affine[3, 0] != pytest.approx(0.0)

    asyncio.run(run())


def test_raycast_hit_pivot_takes_priority_over_model_and_selection():
    async def run():
        cam = np.eye(4, dtype=np.float32)
        cam[3, :3] = [0.0, 0.0, 10.0]
        sess = MockSession(
            props={
                "view.affine": cam.reshape(-1).tolist(),
                "model.extents": [-1.0, -1.0, -1.0, 1.0, 1.0, 1.0],
                "selection.empty": False,
                "selection.extents": [2.0, 4.0, 6.0, 4.0, 6.0, 8.0],
                "hit.lookat": [0.25, -0.5, 1.25],
            }
        )
        ctrl, _ = _make_controller(sess)
        await ctrl._begin_motion()
        assert np.allclose(ctrl._pivot, [0.25, -0.5, 1.25])
        assert ("hit.lookfrom", [0.0, 0.0, 10.0]) in sess.writes
        assert ("hit.direction", [0.0, 0.0, -1.0]) in sess.writes
        assert ("pivot.visible", True) in sess.writes

    asyncio.run(run())


def test_selection_pivot_used_when_selection_non_empty():
    async def run():
        sess = MockSession(
            props={
                "model.extents": [-1.0, -1.0, -1.0, 1.0, 1.0, 1.0],
                "selection.empty": False,
                "selection.extents": [2.0, 4.0, 6.0, 4.0, 6.0, 8.0],
            }
        )
        ctrl, _ = _make_controller(sess)
        await ctrl._begin_motion()
        assert np.allclose(ctrl._pivot, [3.0, 5.0, 7.0])

    asyncio.run(run())


def test_button_triggers_only_on_press():
    async def run():
        sess = MockSession()
        ctrl, reader = _make_controller(sess)
        task = asyncio.create_task(ctrl.start_mouse_event_stream())

        reader.feed_data(_pack_button(0, pressed=True))
        reader.feed_data(_pack_button(0, pressed=False))
        await asyncio.sleep(0.04)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        affine_writes = [v for k, v in sess.writes if k == "view.affine"]
        assert len(affine_writes) == 1

    asyncio.run(run())


def test_reader_eof_ends_motion_and_exits_cleanly():
    async def run():
        sess = MockSession()
        ctrl, reader = _make_controller(sess)
        task = asyncio.create_task(ctrl.start_mouse_event_stream())

        reader.feed_data(_pack_motion(x=100))
        await asyncio.sleep(0.03)
        reader.feed_eof()

        await asyncio.wait_for(task, timeout=0.5)
        motion_writes = [v for k, v in sess.writes if k == "motion"]
        assert motion_writes == [True, False]

    asyncio.run(run())


def test_wamp_resolve_curie_and_full_uri():
    proto = WampProtocol(None)  # type: ignore[arg-type]
    asyncio.run(proto.handle_prefix(Prefix("3dx_rpc", "wss://127.51.68.120/3dconnexion#")))
    assert proto.resolve("3dx_rpc:update") == "wss://127.51.68.120/3dconnexion#update"
    assert proto.resolve("wss://127.51.68.120/3dconnexion#update") == "wss://127.51.68.120/3dconnexion#update"
    assert proto.resolve("plain_uri") == "plain_uri"


def test_wamp_session_rpc_registration_and_cancellation_cleanup():
    class FakeWS:
        def __init__(self, session_ref: list[WampSession]):
            self.session_ref = session_ref
            self.auto_reply = False

        async def send_json(self, data: list[Any]):
            if self.auto_reply:
                # Immediately resolve during send_json to verify no race condition
                call_id = data[2][1]
                await self.session_ref[0].handle_callresult(CallResult(call_id, "ok"))

    async def run():
        ref: list[WampSession] = []
        ws = FakeWS(ref)
        session = WampSession(ws)  # type: ignore[arg-type]
        ref.append(session)

        # Immediate reply during send_json must succeed
        ws.auto_reply = True
        assert await session.client_rpc("topic", "self:read", "prop") == "ok"
        assert session.in_flight_rpcs == {}

        # Cancelled RPC must not leak in_flight_rpcs
        ws.auto_reply = False
        rpc_task = asyncio.create_task(session.client_rpc("topic", "self:read", "prop"))
        await asyncio.sleep(0.01)
        assert len(session.in_flight_rpcs) == 1
        rpc_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await rpc_task
        assert session.in_flight_rpcs == {}

        # Unknown call IDs must not raise
        await session.handle_callresult(CallResult("unknown", None))
        await session.handle_callerror(CallError("unknown", "err", "desc"))

    asyncio.run(run())


def test_config_save_load_precedence_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_file = tmp_path / "spacenav-ws" / "config.json"
    monkeypatch.setenv("SPACENAV_CONFIG_PATH", str(cfg_file))

    cfg = ControllerConfig(sensitivity=1.5, deadzone=20, exponent=2.8, fps=75)
    saved = cfg.save()
    assert saved == cfg_file
    assert json.loads(cfg_file.read_text(encoding="utf-8"))["sensitivity"] == pytest.approx(1.5)

    # Load from disk
    loaded = ControllerConfig.load()
    assert loaded.sensitivity == pytest.approx(1.5)
    assert loaded.deadzone == 20
    assert loaded.exponent == pytest.approx(2.8)
    assert loaded.fps == 75

    # Env vars take precedence over saved JSON
    monkeypatch.setenv("SPACENAV_SENSITIVITY", "0.6")
    overridden = ControllerConfig.load()
    assert overridden.sensitivity == pytest.approx(0.6)
    assert overridden.deadzone == 20

    # Validation rejects out-of-range values
    with pytest.raises(ValueError):
        cfg.update({"sensitivity": -1.0})
    with pytest.raises(ValueError):
        cfg.update({"deadzone": 400})
    with pytest.raises(ValueError):
        cfg.update({"fps": 0})


def test_web_ui_and_config_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv("SPACENAV_CONFIG_PATH", str(cfg_file))
    original = live_config.to_dict()
    try:
        # Homepage renders the Web UI HTML
        resp = homepage()
        assert resp.status_code == 200
        assert "Sensitivity &amp; Response" in resp.body.decode("utf-8")

        # PUT /config updates live_config in place and persists to disk
        updated = update_config(ConfigUpdate(sensitivity=1.4, deadzone=22, exponent=2.6))
        assert live_config.sensitivity == pytest.approx(1.4)
        assert live_config.deadzone == 22
        assert updated["config"]["exponent"] == pytest.approx(2.6)
        assert cfg_file.is_file()

        # GET /config reflects updated live state
        fetched = get_config()
        assert fetched["config"]["sensitivity"] == pytest.approx(1.4)
        assert fetched["config_path"] == str(cfg_file)

        # Invalid values raise HTTP 422
        with pytest.raises(HTTPException) as exc_info:
            update_config(ConfigUpdate(sensitivity=0.0))
        assert exc_info.value.status_code == 422

        # POST /config/reset restores defaults and saves
        reset = reset_config()
        defaults = ControllerConfig().to_dict()
        assert reset["config"] == defaults
        assert live_config.to_dict() == defaults
    finally:
        live_config.update(original)


def test_button_mapping_actions_and_validation():
    async def run():
        sess = MockSession()
        cfg = ControllerConfig(
            fps=100,
            idle_timeout_s=0.05,
            button_mappings={"0": "fit", "1": "toggle_rotation_lock", "2": "toggle_dominant", "3": "none"},
        )
        ctrl, _ = _make_controller(sess, cfg=cfg)

        # Button 1 toggles rotation lock on and off
        await ctrl._handle_button(ButtonEvent(button_id=1, pressed=True))
        assert ctrl._rotation_locked is True
        await ctrl._begin_motion()
        await ctrl._step_motion((0.5, 0.0, 0.0, 0.8, 0.8, 0.8), dt=1 / 60)
        assert np.allclose(ctrl._curr_affine[:3, :3], np.eye(3), atol=1e-6)
        await ctrl._end_motion()

        await ctrl._handle_button(ButtonEvent(button_id=1, pressed=True))
        assert ctrl._rotation_locked is False

        # Button 2 toggles dominant-axis mode (only strongest axis moves)
        await ctrl._handle_button(ButtonEvent(button_id=2, pressed=True))
        assert ctrl._dominant_mode is True
        await ctrl._begin_motion()
        await ctrl._step_motion((0.9, 0.2, 0.3, 0.0, 0.0, 0.0), dt=1 / 60)
        # X moved, Y/Z ignored (so view.extents not written and Z translation is 0)
        assert ctrl._curr_affine[3, 0] != pytest.approx(0.0)
        assert ctrl._curr_affine[3, 1] == pytest.approx(0.0)
        await ctrl._end_motion()

        # Button 0 fits ortho view while preserving near/far clip planes and centering off-origin model
        sess.props["model.extents"] = [2.0, 4.0, 6.0, 4.0, 6.0, 8.0]  # center=(3, 5, 7), half_size=(1, 1, 1)
        sess.writes.clear()
        await ctrl._handle_button(ButtonEvent(button_id=0, pressed=True))
        ext_writes = [v for k, v in sess.writes if k == "view.extents"]
        aff_writes = [v for k, v in sess.writes if k == "view.affine"]
        assert len(ext_writes) == 1
        assert ext_writes[0][2] == -1000.0 and ext_writes[0][5] == 1000.0
        assert ext_writes[0][0] == pytest.approx(-ext_writes[0][3])
        assert ext_writes[0][1] == pytest.approx(-ext_writes[0][4])
        cam_pos = np.asarray(aff_writes[-1]).reshape(4, 4)[3, :3]
        assert cam_pos[0] == pytest.approx(3.0)
        assert cam_pos[1] == pytest.approx(5.0)
        assert cam_pos[2] > 7.0

        # Button 3 ("none") and unmapped button 9 are no-ops
        sess.writes.clear()
        await ctrl._handle_button(ButtonEvent(button_id=3, pressed=True))
        await ctrl._handle_button(ButtonEvent(button_id=9, pressed=True))
        assert sess.writes == []

        # Invalid action name rejected by validation
        with pytest.raises(ValueError):
            cfg.update({"button_mappings": {"0": "invalid_action"}})

        # fit_iso positions camera in Top-Right-Front (+X, +Y, +Z) octant relative to front view
        cfg.update({"button_mappings": {"0": "fit_iso"}})
        sess.props["model.extents"] = [-1.0, -1.0, -1.0, 1.0, 1.0, 1.0]
        sess.writes.clear()
        await ctrl._handle_button(ButtonEvent(button_id=0, pressed=True))
        iso_affine = np.asarray([v for k, v in sess.writes if k == "view.affine"][-1]).reshape(4, 4)
        R = iso_affine[:3, :3]
        assert np.allclose(R.T @ R, np.eye(3), atol=1e-5)
        assert np.linalg.det(R) == pytest.approx(1.0, abs=1e-5)
        cam_dir = iso_affine[3, :3] / np.linalg.norm(iso_affine[3, :3])
        expected = np.array([1.0, 1.0, 1.0]) / np.sqrt(3.0)
        assert np.allclose(cam_dir, expected, atol=1e-5)

    asyncio.run(run())


def test_per_axis_rotation_sensitivity_and_zero_roll():
    async def run():
        sess = MockSession()
        cfg = ControllerConfig(fps=60, rot_per_axis=True, pitch_sensitivity=2.0, yaw_sensitivity=0.5, roll_sensitivity=0.0)
        ctrl, _ = _make_controller(sess, cfg=cfg)

        await ctrl._begin_motion()
        # Roll only with roll_sensitivity=0.0 should leave orientation unchanged
        await ctrl._step_motion((0.0, 0.0, 0.0, 0.0, 0.0, 0.8), dt=1 / 60)
        assert np.allclose(ctrl._curr_affine[:3, :3], np.eye(3), atol=1e-6)

        # Pitch with pitch_sensitivity=2.0 should rotate around X
        await ctrl._step_motion((0.0, 0.0, 0.0, 0.5, 0.0, 0.0), dt=1 / 60)
        assert not np.allclose(ctrl._curr_affine[:3, :3], np.eye(3), atol=1e-4)

        # When rot_per_axis is False, per-axis values remain stored but dormant (roll works via rot_sensitivity)
        cfg.rot_per_axis = False
        await ctrl._end_motion()
        await ctrl._begin_motion()
        await ctrl._step_motion((0.0, 0.0, 0.0, 0.0, 0.0, 0.8), dt=1 / 60)
        assert not np.allclose(ctrl._curr_affine[:3, :3], np.eye(3), atol=1e-4)
        assert cfg.roll_sensitivity == pytest.approx(0.0)

    asyncio.run(run())


def test_per_axis_pan_sensitivity_and_zero_vertical():
    async def run():
        sess = MockSession()
        cfg = ControllerConfig(fps=60, pan_per_axis=True, pan_x_sensitivity=2.0, pan_y_sensitivity=0.0)
        ctrl, _ = _make_controller(sess, cfg=cfg)

        await ctrl._begin_motion()
        await ctrl._step_motion((0.5, 0.0, 0.8, 0.0, 0.0, 0.0), dt=1 / 60)
        assert ctrl._curr_affine[3, 0] != pytest.approx(0.0)
        assert ctrl._curr_affine[3, 1] == pytest.approx(0.0)

        # When pan_per_axis is False, pan_y_sensitivity=0.0 is dormant and vertical pan uses pan_sensitivity
        cfg.pan_per_axis = False
        await ctrl._end_motion()
        await ctrl._begin_motion()
        await ctrl._step_motion((0.0, 0.0, 0.8, 0.0, 0.0, 0.0), dt=1 / 60)
        assert ctrl._curr_affine[3, 1] != pytest.approx(0.0)
        assert cfg.pan_y_sensitivity == pytest.approx(0.0)

    asyncio.run(run())
