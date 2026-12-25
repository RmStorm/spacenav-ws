# Websockets exposer for the spacenav driver (spacenav‑ws)

![PyPI version](https://img.shields.io/pypi/v/spacenav-ws)
![Build Status](https://github.com/rmstorm/spacenav-ws/workflows/Test/badge.svg)
![License](https://img.shields.io/github/license/rmstorm/spacenav-ws)

## Table of Contents

- [About](#about)  
- [Prerequisites](#prerequisites)  
- [Usage](#usage)  
- [Tuning & Configuration](#tuning--configuration)  
- [Development](#developing)  

## About

**spacenav‑ws** is a tiny Python CLI that exposes your 3Dconnexion SpaceMouse over a secure WebSocket, so Onshape on Linux can finally consume it. Under the hood it reverse‑engineers the same traffic Onshape’s Windows client uses and proxies it into your browser.

This lets you use [FreeSpacenav/spacenavd](https://github.com/FreeSpacenav/spacenavd) on Linux with Onshape.

## Prerequisites

- [uv/uvx](https://docs.astral.sh/uv/getting-started/installation/) or another Python env manager.
- A running instance of [spacenavd](https://github.com/FreeSpacenav/spacenavd)  
- A modern browser (Chrome/Firefox) with a userscript manager (Tampermonkey/Greasemonkey)  

## Usage

1. **Validate spacenavd**
```bash
uvx spacenav-ws@latest read-mouse
# → should print spacemouse events
```

2. **Run the server and trust the cert**
```bash
uvx spacenav-ws@latest serve
```
Now open: [https://127.51.68.120:8181](https://127.51.68.120:8181). When prompted, add a browser exception for the self‑signed cert.

> **Optional — avoid Chrome's "Not secure" warning on `cad.onshape.com` with `mkcert`:**
>
> Accepting a self-signed certificate exception causes Chrome to mark `cad.onshape.com` as "Not secure" because the page opens a WebSocket to an untrusted cert. To use a locally trusted certificate instead, generate one with [mkcert](https://github.com/FiloSottile/mkcert) (on Fedora: `sudo dnf install mkcert nss-tools`):
>
> ```bash
> mkcert -install
> mkdir -p ~/.local/share/spacenav-ws
> mkcert \
>   -cert-file ~/.local/share/spacenav-ws/ip.crt \
>   -key-file ~/.local/share/spacenav-ws/ip.key \
>   127.51.68.120
> ```
>
> Then pass the cert and key to `spacenav-ws serve` (and restart Chrome once after `mkcert -install`):
>
> ```bash
> uv run spacenav-ws serve \
>   --ssl-certfile ~/.local/share/spacenav-ws/ip.crt \
>   --ssl-keyfile ~/.local/share/spacenav-ws/ip.key
> ```

3. **Install Tampermonkey and add the userscript**

Install [Tampermonkey](https://addons.mozilla.org/en-US/firefox/addon/tampermonkey/?utm_source=addons.mozilla.org&utm_medium=referral&utm_content=search). After installing, click this [link](https://greasyfork.org/en/scripts/533516-onshape-3d-mouse-on-linux-in-page-patch) for one‑click install of the script.

4. **Open an Onshape document and test your mouse!**

### Running automatically on login (`systemd --user`)

A sample user service unit is included at [additional/spacenav-ws.service](additional/spacenav-ws.service). To run `spacenav-ws` automatically in the background on Linux:

```bash
mkdir -p ~/.config/systemd/user
cp additional/spacenav-ws.service ~/.config/systemd/user/spacenav-ws.service
# Edit ExecStart if needed (e.g. path to uvx/spacenav-ws or --ssl-certfile/--ssl-keyfile)
systemctl --user daemon-reload
systemctl --user enable --now spacenav-ws.service
```

Check logs at any time with `journalctl --user -u spacenav-ws.service -f`.

## Tuning & Configuration

While `spacenav-ws serve` is running, open [https://127.51.68.120:8181](https://127.51.68.120:8181) to tune sensitivity and response settings live:

- **Overall / Rotation / Pan / Zoom sensitivity**
- **Deadzone** (raw `spacenavd` units out of 350)
- **Response curve exponent** (higher values give finer control near center with faster top speed at full deflection)
- **Update rate (FPS)**
- **Hardware button mappings** (`Fit & Front View`, `Fit & Isometric View`, `Fit View`, `Toggle Rotation Lock`, `Toggle Dominant Axis`, or `Disabled`)
- **Live response-curve preview** showing the deadzone, scaled output curve, and real-time puck deflection

Changes take effect immediately in active Onshape tabs (no restart or page reload needed) and are automatically saved to `~/.config/spacenav-ws/config.json` (or `$XDG_CONFIG_HOME/spacenav-ws/config.json`, overridable with `SPACENAV_CONFIG_PATH`).

You can also override any setting for a single run via CLI flags:

```bash
uv run spacenav-ws serve --sensitivity 1.2 --deadzone 20 --exponent 2.3 --fps 60
```

Configuration precedence is: **defaults < saved `config.json` < CLI flags / `SPACENAV_*` environment variables**.

## Developing

```bash
git clone https://github.com/you/spacenav-ws.git
cd spacenav-ws
uv run spacenav-ws serve --hot-reload
```

This starts the server with Uvicorn's `code watching / hot reload` feature enabled. When making changes the server restarts and any websocket state is nuked, however, Onshape should immediately reconnect automatically! This makes for a very smooth and fast iteration workflow.

### Running tests

Unit tests are written with `pytest` (included in the `dev` dependency group):

```bash
uv run pytest
```

For verbose output:

```bash
uv run pytest -v
```
