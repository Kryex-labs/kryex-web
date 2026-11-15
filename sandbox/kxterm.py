"""The Code tab's terminal on Kryex web: a real shell on the person's own cloud machine, inside the same sandbox the
agent's commands run in (same user, same files, same network rules) -- nothing it can do that the agent can't.

    /kxweb/term/create {convId, cwd, cols, rows} -> {termId, label, cwd, shell}
    /kxweb/term/write  {termId, data}
    /kxweb/term/resize {termId, cols, rows}
    /kxweb/term/kill   {termId}
    /kxweb/term/list   {convId}                   -> [{termId, label, cwd, alive, buffer}]
Output goes to every open tab of this person as {type: "kx_term", event: "data" | "exit", termId, ...}.
A terminal outlives a page reload (list() hands back its recent output); MAX_TERMS at most; cwd stays under /data.
"""
import asyncio
import fcntl
import os
import secrets
import shutil
import signal
import struct
import termios

DATA_DIR = os.environ.get("DATA_DIR", "/data")
MAX_TERMS = 8
BUFFER = 64 * 1024
MAX_WRITE = 64 * 1024


class Terminals:
    def __init__(self, push, env_fn):
        self.push = push              # push(dict) -> every open tab
        self.env_fn = env_fn          # the agent's own environment (HOME, git through Kryex Cloud, ...)
        self.terms: dict[str, dict] = {}

    def _cwd(self, want: str) -> str:
        want = os.path.realpath(str(want or ""))
        root = os.path.realpath(DATA_DIR)
        if want.startswith(root + os.sep) and os.path.isdir(want):
            return want
        ws = os.path.join(DATA_DIR, "workspace")
        return ws if os.path.isdir(ws) else root

    async def create(self, body: dict):
        live = [t for t in self.terms.values() if t["alive"]]
        if len(live) >= MAX_TERMS:
            return 429, {"error": f"At most {MAX_TERMS} terminals at once. Close one first."}
        shell = shutil.which("bash") or "/bin/sh"
        cwd = self._cwd(body.get("cwd"))
        master, slave = os.openpty()
        self._size(master, body.get("cols"), body.get("rows"))
        env = {**self.env_fn(), "TERM": "xterm-256color", "COLORTERM": "truecolor", "PS1": r"\w \$ "}
        proc = await asyncio.create_subprocess_exec(
            shell, "-i", cwd=cwd, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
        os.close(slave)
        os.set_blocking(master, False)
        tid = "t" + secrets.token_hex(6)
        t = {"id": tid, "conv": str(body.get("convId") or ""), "cwd": cwd, "shell": shell, "label": os.path.basename(shell),
             "proc": proc, "fd": master, "buf": b"", "alive": True}
        self.terms[tid] = t
        asyncio.get_running_loop().add_reader(master, self._read, tid)
        asyncio.create_task(self._wait(tid))
        return 200, {"termId": tid, "label": t["label"], "cwd": cwd, "shell": shell}

    def _size(self, fd, cols, rows):
        try:
            c = max(10, min(int(cols or 80), 500))
            r = max(2, min(int(rows or 24), 300))
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", r, c, 0, 0))
        except Exception:
            pass

    def _read(self, tid):
        t = self.terms.get(tid)
        if not t:
            return
        try:
            data = os.read(t["fd"], 65536)
        except BlockingIOError:
            return
        except OSError:
            data = b""
        if not data:
            asyncio.get_running_loop().remove_reader(t["fd"])
            return
        t["buf"] = (t["buf"] + data)[-BUFFER:]
        self.push({"type": "kx_term", "event": "data", "termId": tid, "data": data.decode("utf-8", "replace")})

    async def _wait(self, tid):
        t = self.terms[tid]
        code = await t["proc"].wait()
        t["alive"] = False
        try:
            asyncio.get_running_loop().remove_reader(t["fd"])
        except Exception:
            pass
        try:
            os.close(t["fd"])
        except OSError:
            pass
        self.push({"type": "kx_term", "event": "exit", "termId": tid, "exitCode": code})

    def write(self, body: dict):
        t = self.terms.get(str(body.get("termId") or ""))
        if not t or not t["alive"]:
            return 404, {"error": "That terminal has closed."}
        data = str(body.get("data") or "").encode("utf-8")[:MAX_WRITE]
        try:
            os.write(t["fd"], data)
        except BlockingIOError:
            pass
        except OSError:
            return 410, {"error": "That terminal has closed."}
        return 200, {}

    def resize(self, body: dict):
        t = self.terms.get(str(body.get("termId") or ""))
        if t and t["alive"]:
            self._size(t["fd"], body.get("cols"), body.get("rows"))
        return 200, {}

    def kill(self, body: dict):
        t = self.terms.pop(str(body.get("termId") or ""), None)
        if t and t["alive"]:
            try:
                os.killpg(t["proc"].pid, signal.SIGHUP)
            except Exception:
                pass
        return 200, {}

    def list(self, body: dict):
        conv = str(body.get("convId") or "")
        return 200, {"terms": [{"termId": t["id"], "label": t["label"], "cwd": t["cwd"], "alive": t["alive"],
                                "buffer": t["buf"].decode("utf-8", "replace")}
                               for t in self.terms.values() if t["conv"] == conv]}

    def stop_all(self):
        for tid in list(self.terms):
            self.kill({"termId": tid})

    async def handle(self, path: str, body: dict):
        if path == "/kxweb/term/create":
            return await self.create(body)
        if path == "/kxweb/term/write":
            return self.write(body)
        if path == "/kxweb/term/resize":
            return self.resize(body)
        if path == "/kxweb/term/kill":
            return self.kill(body)
        if path == "/kxweb/term/list":
            return self.list(body)
        return 404, {"error": "unknown"}
