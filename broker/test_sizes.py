"""Machines sized by what the person is doing -- test [SZ] (broker/gke.py SIZES / ensure, app.py resize_for).

    python broker/test_sizes.py

  SZ1 a Chat machine is small (a quarter CPU guaranteed, may burst to one; 1.5 GiB); a Code machine is the full one;
      every machine says its size (kryex/size)
  SZ2 starting fresh: the size asked for
  SZ3 Code asked while a Chat-size machine runs: grown to Code size when nothing is running (may_resize says yes),
      kept as it is when a reply is running (may_resize says no)
  SZ4 a Code machine is never shrunk when Chat asks
  SZ5 an image upgrade keeps the bigger of the two sizes
  SZ6 resize_for: yes only when the machine reports no running turns; an older machine that can't say: only with no
      tab open and a quiet minute
"""
import asyncio, base64, os, sys
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
os.environ["USER_DATA_BUCKET"] = "kryex-web-userdata-test"
os.environ.setdefault("SANDBOX_IMAGE", "img:new"); os.environ.setdefault("GKE_ENDPOINT", "https://127.0.0.1")
os.environ.setdefault("GKE_CA", base64.b64encode(b"x").decode())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gke, machines as M

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")

UID = "user-sizes-1"
NAME = M.machine_name(UID)


class FakeK8s:
    def __init__(self):
        self.pods, self.created = {}, []
        self.secret = {"data": {k: base64.b64encode(v.encode()).decode() for k, v in
                                {"token": "t", "data_key": "k", "device_id": "dev"}.items()}}

    async def req(self, method, path, body=None, ok=None):
        p = path.split("?")[0]
        if p.endswith(f"/secrets/{NAME}"):
            return (200, self.secret) if method == "GET" else (201, {})
        if p.endswith("/secrets") and method == "POST":           # a pod's one-time boot code (<name>-boot)
            return 201, body
        if p.endswith(f"/secrets/{NAME}-boot"):
            return 404, {}
        if "/persistentvolumeclaims/" in p:
            return 404, {}
        if p.endswith("/pods") and method == "GET":
            return 200, {"items": [x for x in self.pods.values() if x["status"]["phase"] == "Running"]}
        if p.endswith("/pods") and method == "POST":
            doc = dict(body)
            doc["status"] = {"phase": "Running", "podIP": "10.0.0.9",
                             "conditions": [{"type": "Ready", "status": "True"}]}
            self.pods[doc["metadata"]["name"]] = doc
            self.created.append(doc)
            return 201, doc
        if f"/pods/{NAME}" in p:
            if method == "GET":
                return (200, self.pods[NAME]) if NAME in self.pods else (404, {})
            if method == "DELETE":
                self.pods.pop(NAME, None)
                return 200, {}
        return 404, {}

    async def req_patch(self, path, body):
        return 200, {}


def provider():
    p = gke.GKEProvider.__new__(gke.GKEProvider)
    p.k8s = FakeK8s()
    p.locks, p.tried, p.updated_at = {}, set(), {}
    return p


def res(doc):
    c = doc["spec"]["containers"][0]["resources"]
    return c["requests"]["cpu"], c["limits"]["cpu"], c["requests"]["memory"], doc["metadata"]["annotations"].get("kryex/size")


async def yes(endpoint):
    return True


async def no(endpoint):
    return False


async def main():
    print("[SZ1] the two sizes")
    chat, code = gke._pod_doc(NAME, "web", own_disk=False, size="chat"), gke._pod_doc(NAME, "web", own_disk=False, size="code")
    check("SZ1 Chat: 250m guaranteed, bursts to 1 CPU, 1.5 GiB; Code: 1 CPU, 2 GiB; each says its size",
          res(chat) == ("250m", "1", "1536Mi", "chat") and res(code) == ("1", "1", "2Gi", "code")
          and chat["spec"]["containers"][0]["resources"]["limits"]["memory"] == "1536Mi", (res(chat), res(code)))

    print("[SZ2] fresh start")
    p = provider()
    await p.ensure(UID, lambda d: "web", size="chat")
    check("SZ2 a new Chat machine is Chat size", res(p.k8s.created[-1])[3] == "chat", res(p.k8s.created[-1]))

    print("[SZ3] Code asked while Chat-size runs")
    n0 = len(p.k8s.created)
    await p.ensure(UID, lambda d: "web", size="code", may_resize=no)
    kept = len(p.k8s.created) == n0 and gke.size_of(p.k8s.pods[NAME]) == "chat"
    await p.ensure(UID, lambda d: "web", size="code", may_resize=yes)
    grown = len(p.k8s.created) == n0 + 1 and gke.size_of(p.k8s.pods[NAME]) == "code"
    check("SZ3 a reply running: kept at Chat size; nothing running: grown to Code size", kept and grown,
          (kept, grown, [res(d) for d in p.k8s.created]))

    print("[SZ4] never shrunk")
    n1 = len(p.k8s.created)
    await p.ensure(UID, lambda d: "web", size="chat", may_resize=yes)
    check("SZ4 Chat asked while Code-size runs: stays Code size, nothing recreated",
          len(p.k8s.created) == n1 and gke.size_of(p.k8s.pods[NAME]) == "code", [res(d) for d in p.k8s.created])

    print("[SZ5] image upgrade keeps the size")
    p2 = provider()
    await p2.ensure(UID, lambda d: "web", size="code")
    p2.k8s.pods[NAME]["spec"]["containers"][0]["image"] = "img:old"

    async def up(endpoint):
        return True
    await p2.ensure(UID, lambda d: "web", size="chat", may_upgrade=up)
    check("SZ5 an upgraded Code machine stays Code size (even when Chat asked)",
          gke.size_of(p2.k8s.pods[NAME]) == "code" and p2.k8s.pods[NAME]["spec"]["containers"][0]["image"] == gke.IMAGE,
          res(p2.k8s.pods[NAME]))

    print("[SZ6] resize_for")
    import app as A
    answers = {}

    async def fake_control(endpoint, payload, timeout=90):
        return answers["st"]
    A.machine_control = fake_control
    ok = A.resize_for(UID)
    e = gke.Endpoint(ws_url="ws://x", token="t", device_id="d") if hasattr(gke, "Endpoint") else None
    answers["st"] = {"turns_running": 0, "clients": 2, "quiet_s": 1}
    a1 = await ok(e)
    answers["st"] = {"turns_running": 1, "clients": 0, "quiet_s": 999}
    a2 = await ok(e)
    answers["st"] = {"clients": 0, "quiet_s": 120}
    a3 = await ok(e)
    answers["st"] = {"clients": 1, "quiet_s": 120}
    a4 = await ok(e)
    check("SZ6 grow when no turn runs (tabs may be open), not while one runs; older machines: no tab + quiet minute",
          a1 is True and a2 is False and a3 is True and a4 is False, (a1, a2, a3, a4))


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
