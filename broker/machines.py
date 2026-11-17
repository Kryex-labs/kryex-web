"""Cloud machines: one private sandbox per person (docs/ARCHITECTURE.md).

A provider starts (or finds) a person's machine and returns how the broker reaches it. The broker never hands
these details to a browser.

  DockerProvider -- local development: a container per person on this computer, ports bound to 127.0.0.1.
  (GKEProvider   -- production, in gke.py: a gVisor pod + persistent disk per person.)

Each machine has three secrets of its own, created once and kept with the machine:
  token     the broker's password to the machine's sandboxd (constant-time checked there)
  data_key  the key the Kryex backend encrypts its stored secrets with
  device_id the installation id Kryex Cloud ties this machine's licences to
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import socket
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import aiohttp


def machine_name(user_id: str) -> str:
    """Stable, non-reversible name for a person's machine (no user id or email in resource names)."""
    return "kxm-" + hashlib.sha256(f"kryex-web:{user_id}".encode()).hexdigest()[:20]


def new_secrets() -> dict:
    return {"token": base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("="),
            "data_key": base64.b64encode(os.urandom(32)).decode(),
            "device_id": uuid.uuid4().hex}


@dataclass
class Endpoint:
    ws_url: str        # base: <ws_url>/ws (the relay) and <ws_url>/control (status, sign-in)
    token: str
    device_id: str = ""   # the machine's installation id (presence reports to Kryex Cloud are about it)
    updated_at: float = 0.0  # when the machine was last replaced by a newer image (0 = never / unknown)


class DockerProvider:
    """Local development only. Mirrors the production pod's lockdown with Docker's equivalents."""

    def __init__(self, image: str, state_file: Path, env: dict):
        self.image = image
        self.state_file = state_file
        self.env = env                     # extra environment for every machine (KRYEX_CLOUD_URL, app version)
        self.lock = asyncio.Lock()
        self.seen_running: dict[str, float] = {}   # name -> when docker last said it was running (skip re-checks)

    def _state(self) -> dict:
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save(self, st: dict):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(st, indent=1), encoding="utf-8")

    @staticmethod
    def _free_port() -> int:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    @staticmethod
    async def _docker(*args: str) -> subprocess.CompletedProcess:
        # In a worker thread: the docker CLI takes seconds on Windows and must never freeze the event loop
        # (it did: four tabs at once stalled every request and WebSocket behind it).
        env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
        return await asyncio.to_thread(subprocess.run, ["docker", *args], capture_output=True, text=True, env=env)

    async def device_id(self, user_id: str) -> str:
        """The person's machine's device id, without starting it."""
        name = machine_name(user_id)
        async with self.lock:
            st = self._state()
            if name not in st:
                st[name] = {**new_secrets(), "port": self._free_port()}
                self._save(st)
            return st[name]["device_id"]

    async def ensure(self, user_id: str, app_version_for, may_upgrade=None, size: str = "chat",
                     may_resize=None) -> Endpoint:
        """Start (or find) the person's machine. app_version_for(device_id) gives the web client credential."""
        name = machine_name(user_id)
        async with self.lock:
            st = self._state()
            rec = st.get(name)
            if not rec:
                rec = {**new_secrets(), "port": self._free_port()}
                st[name] = rec
                self._save(st)
            # The docker CLI is slow on Windows; a container seen running moments ago still is.
            running = time.monotonic() - self.seen_running.get(name, -1e9) < 15 or                 (await self._docker("inspect", "-f", "{{.State.Running}}", name)).stdout.strip() == "true"
            if not running:
                await self._docker("rm", "-f", name)
                env = {**self.env, "SANDBOX_TOKEN": rec["token"], "SANDBOX_DATA_KEY": rec["data_key"],
                       "SANDBOX_DEVICE_ID": rec["device_id"], "KRYEX_APP_VERSION": app_version_for(rec["device_id"])}
                args = ["run", "-d", "--name", name, "--read-only", "--tmpfs", "/tmp", "--cap-drop", "ALL",
                        "--security-opt", "no-new-privileges", "--pids-limit", "512", "--memory", "2g", "--cpus", "1",
                        "-v", f"{name}-data:/data", "-p", f"127.0.0.1:{rec['port']}:8080",
                        "--add-host", "host.docker.internal:host-gateway"]
                for k, v in env.items():
                    args += ["-e", f"{k}={v}"]
                r = await self._docker(*args, self.image)
                if r.returncode != 0:
                    raise RuntimeError(f"could not start the machine: {r.stderr.strip()[:300]}")
        await self._wait_healthy(f"http://127.0.0.1:{rec['port']}/healthz")
        self.seen_running[name] = time.monotonic()
        return Endpoint(ws_url=f"ws://127.0.0.1:{rec['port']}", token=rec["token"], device_id=rec["device_id"])

    @staticmethod
    async def _wait_healthy(url: str, timeout: float = 60):
        deadline = asyncio.get_running_loop().time() + timeout
        async with aiohttp.ClientSession() as s:
            while asyncio.get_running_loop().time() < deadline:
                try:
                    async with s.get(url, timeout=aiohttp.ClientTimeout(total=2)) as r:
                        if r.status == 200:
                            return
                except Exception:
                    pass
                await asyncio.sleep(0.5)
        raise RuntimeError("the machine did not become healthy in time")

    async def delete(self, user_id: str):
        name = machine_name(user_id)
        async with self.lock:
            await self._docker("rm", "-f", name)
            await self._docker("volume", "rm", f"{name}-data")
            st = self._state()
            st.pop(name, None)
            self._save(st)
