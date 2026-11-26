"""Code on the web without GitHub, against a RUNNING machine -- test [PF], through the same connection the page uses
(sandboxd /ws + the Kryex backend inside):

    docker run -d --name kx-pf -p 127.0.0.1:18080:8080 -e SANDBOX_TOKEN=test-token-123 -e SANDBOX_DEVICE_ID=dev-pf <image>
    python sandbox/test_project_flow_live.py [ws://127.0.0.1:18080/ws] [token]

  PF1 "Start a new project": /kxweb/project/new -> /data/workspace/my_projects/<name> on the machine
  PF2 it is in the Code tab's resume list as a project on this machine (local: true)
  PF3 the backend sees it as a workspace: the Files panel's tree lists its README
  PF4 Download project: /code/files/zip makes <name>.zip; it comes down in pieces (/code/files/raw) as a real zip of
      the project (under <name>/); /code/files/zip_done removes it -- reading it again fails
  PF5 the same name again -> <name>-2; a name with ../ -> a safe one inside my_projects
"""
import asyncio, base64, io, json, sys, zipfile
from websockets.asyncio.client import connect

URL = sys.argv[1] if len(sys.argv) > 1 else "ws://127.0.0.1:18080/ws"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token-123"
PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:400]}")


async def main():
    n = [0]

    async def rpc(ws, path, body=None, timeout=60):
        n[0] += 1
        rid = f"pf{n[0]}"
        await ws.send(json.dumps({"command": "rpc", "id": rid, "method": "POST", "path": path, "body": body or {}}))
        while True:
            f = json.loads(await asyncio.wait_for(ws.recv(), timeout))
            if f.get("id") == rid and f.get("type") in ("response", "error"):
                return f.get("status"), f.get("body") or {}

    async with connect(URL, additional_headers={"Authorization": f"Bearer {TOKEN}"}, max_size=64 * 1024 * 1024) as ws:
        first = json.loads(await asyncio.wait_for(ws.recv(), 60))
        print("machine:", first.get("type"))
        st, out = await rpc(ws, "/kxweb/project/new", {"name": "Coffee Shop"})
        path = out.get("path", "")
        check("PF1 a new project on the machine", st == 200 and path == "/data/workspace/my_projects/Coffee-Shop", (st, out))

        st, out = await rpc(ws, "/kxweb/github/local", {})
        mine = [r for r in out.get("repos", []) if r.get("full_name") == "my_projects/Coffee-Shop"]
        check("PF2 in the resume list as a project on this machine", st == 200 and mine and mine[0].get("local") is True, out)

        st, out = await rpc(ws, "/code/files/tree", {"root": path, "path": ""})
        names = [e.get("name") for e in out.get("entries", [])]
        check("PF3 the Files panel's tree lists its README", st == 200 and out.get("ok") and "README.md" in names, out)

        st, z = await rpc(ws, "/code/files/zip", {"root": path})
        data, off = b"", 0
        if z.get("ok"):
            for _ in range(20):
                st2, piece = await rpc(ws, "/code/files/raw", {"root": z["dir"], "path": z["name"], "offset": off})
                if not piece.get("ok"):
                    break
                raw = base64.b64decode(piece["data_b64"]); data += raw; off += len(raw)
                if piece.get("eof"):
                    break
        listed = []
        try:
            listed = sorted(zipfile.ZipFile(io.BytesIO(data)).namelist())
        except Exception as e:
            listed = [f"not a zip: {e}"]
        check("PF4 Download project: <name>.zip in pieces, a real zip of the project under <name>/",
              z.get("ok") and z.get("name") == "Coffee-Shop.zip" and listed == ["Coffee-Shop/README.md"], (z, listed))
        st, done = await rpc(ws, "/code/files/zip_done", {"dir": z.get("dir", "")})
        st, again = await rpc(ws, "/code/files/raw", {"root": z.get("dir", ""), "path": z.get("name", ""), "offset": 0})
        check("PF4b zip_done removes it from the machine", done.get("ok") and not again.get("ok"), (done, again))

        st, out2 = await rpc(ws, "/kxweb/project/new", {"name": "Coffee Shop"})
        st, out3 = await rpc(ws, "/kxweb/project/new", {"name": "../../home/x"})
        check("PF5 same name -> -2; ../ -> a safe name inside my_projects",
              out2.get("path") == "/data/workspace/my_projects/Coffee-Shop-2"
              and str(out3.get("path", "")).startswith("/data/workspace/my_projects/") and ".." not in out3.get("path", ""), (out2, out3))


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
