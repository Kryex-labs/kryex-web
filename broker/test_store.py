"""Machines without their own disk, broker side -- test [ST] (broker/store.py, gke.py, app.py store-token).

    python broker/test_store.py

  ST1 the storage-key endpoint: the machine's own SANDBOX_TOKEN -> a key; a wrong token, another machine's name, a bad
      name, no token -> 403; a browser Origin -> 403; flooding one machine -> 429
  ST2 a new person's machine: /data is the node's temporary disk (no disk of its own), the storage folder and the key
      address in its environment, 60 s to finish its final save
  ST3 an older machine whose disk has not been copied yet keeps its disk (and saves to storage); once copied
      (kryex/migrated), its next start uses storage; storage off -> today's disk, unchanged
  ST4 the migration mark is set only when the machine reports a complete copy, and never removes anything
  ST6 store-token only from the machines' own address (MACHINE_EGRESS_IPS); production with none set refuses
"""
import asyncio, base64, json, os, sys
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
os.environ["USER_DATA_BUCKET"] = "kryex-web-userdata-test"
os.environ.setdefault("SANDBOX_IMAGE", "img"); os.environ.setdefault("GKE_ENDPOINT", "https://127.0.0.1"); os.environ.setdefault("GKE_CA", base64.b64encode(b"x").decode())
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store
import gke

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")

NAME = "kxm-" + "a" * 20
OTHER = "kxm-" + "b" * 20


class FakeK8s:
    def __init__(self):
        self.objs = {f"/api/v1/namespaces/machines/secrets/{NAME}": {"data": {"token": base64.b64encode(b"tok-a").decode()}},
                     f"/api/v1/namespaces/machines/secrets/{OTHER}": {"data": {"token": base64.b64encode(b"tok-b").decode()}}}
        self.patches = []

    async def req(self, method, path, body=None, ok=None):
        if method == "GET":
            o = self.objs.get(path.split("?")[0])
            return (200, o) if o is not None else (404, {})
        if method == "POST":
            return 201, body or {}
        return 200, {}

    async def req_patch(self, path, body):
        self.patches.append((path, body))
        o = self.objs.setdefault(path, {"metadata": {}})
        o.setdefault("metadata", {}).setdefault("annotations", {}).update(body["metadata"]["annotations"])
        return 200, o


async def fake_key(machine):
    return {"token": f"key-for-{machine}", "expires_in": 3500}

store.storage_key = fake_key


def provider():
    p = gke.GKEProvider.__new__(gke.GKEProvider)
    p.k8s = FakeK8s()
    p.locks, p.tried, p.updated_at = {}, set(), {}
    return p


async def main():
    p = provider()
    print("[ST1] storage key")
    ok = await p.storage_key_for(NAME, "tok-a")
    bad = await p.storage_key_for(NAME, "tok-b")
    cross = await p.storage_key_for(OTHER, "tok-a")
    badname = await p.storage_key_for("../secrets/x", "tok-a")
    empty = await p.storage_key_for(NAME, "")
    check("ST1a own token -> its own folder's key; wrong token / other machine / bad name / no token -> refused",
          ok == {"token": f"key-for-{NAME}", "expires_in": 3500} and bad is None and cross is None and badname is None and empty is None,
          (ok, bad, cross, badname, empty))
    from aiohttp.test_utils import TestClient, TestServer
    import app as A
    A.machines = p
    c = TestClient(TestServer(A.build_app()))
    await c.start_server()
    try:
        r1 = await c.post("/api/machine/store-token", headers={"Authorization": "Bearer tok-a", "X-Kryex-Machine": NAME})
        j1 = await r1.json()
        r2 = await c.post("/api/machine/store-token", headers={"Authorization": "Bearer tok-b", "X-Kryex-Machine": NAME})
        r3 = await c.post("/api/machine/store-token", headers={"Authorization": "Bearer tok-a", "X-Kryex-Machine": NAME,
                                                              "Origin": "https://evil.example"})
        check("ST1b the endpoint: own token -> key (no-store); wrong token -> 403; a browser Origin -> 403",
              r1.status == 200 and j1.get("token") == f"key-for-{NAME}" and r1.headers.get("Cache-Control") == "no-store"
              and r2.status == 403 and r3.status == 403, (r1.status, j1, r2.status, r3.status))
        codes = []
        for _ in range(32):
            r = await c.post("/api/machine/store-token", headers={"Authorization": "Bearer tok-a", "X-Kryex-Machine": OTHER})
            codes.append(r.status)
        check("ST1c flooding one machine's key -> 429", 429 in codes, codes[-5:])
        # ST6: only from the machines' own address (the cluster's NAT); prod with no list set refuses
        A.MACHINE_EGRESS_IPS = {"136.85.44.205"}
        r6 = await c.post("/api/machine/store-token", headers={"Authorization": "Bearer tok-a", "X-Kryex-Machine": NAME})
        A.MACHINE_EGRESS_IPS = {"127.0.0.1"}
        r7 = await c.post("/api/machine/store-token", headers={"Authorization": "Bearer tok-a", "X-Kryex-Machine": NAME})
        A.MACHINE_EGRESS_IPS = set(); prod = A.PROD; A.PROD = True
        r8 = await c.post("/api/machine/store-token", headers={"Authorization": "Bearer tok-a", "X-Kryex-Machine": NAME})
        A.PROD = prod
        check("ST6 a valid token from outside the machines' address -> 403; from it -> key; prod with no list -> 403",
              r6.status == 403 and r7.status == 200 and r8.status == 403, (r6.status, r7.status, r8.status))
    finally:
        await c.close()

    print("[ST2] a new person's machine")
    pod = gke._pod_doc(NAME, "web", own_disk=False)
    spec = pod["spec"]
    env = {e["name"]: e.get("value") for e in spec["containers"][0]["env"]}
    vol = next(v for v in spec["volumes"] if v["name"] == "data")
    check("ST2 temporary /data (no disk of its own), folder + key address in env, 60 s grace, its temporary space",
          "emptyDir" in vol and "persistentVolumeClaim" not in vol and env.get("KX_STORE_PREFIX") == f"m/{NAME}/"
          and env.get("KX_STORE_BUCKET") == "kryex-web-userdata-test" and env.get("KX_STORE_TOKEN_URL", "").endswith("/api/machine/store-token")
          and env.get("KX_MACHINE") == NAME and spec["terminationGracePeriodSeconds"] == 60
          and spec["containers"][0]["resources"]["limits"]["ephemeral-storage"] == gke.TEMP_EPHEMERAL, (vol, env, spec["terminationGracePeriodSeconds"]))

    print("[ST3] older machines")
    p2 = provider()
    pvc_path = f"/api/v1/namespaces/machines/persistentvolumeclaims/{NAME}-data"
    new_person = await p2._own_disk(NAME)
    p2.k8s.objs[pvc_path] = {"metadata": {"annotations": {}}}
    legacy = await p2._own_disk(NAME)
    pod_l = gke._pod_doc(NAME, "web", own_disk=True)
    vol_l = next(v for v in pod_l["spec"]["volumes"] if v["name"] == "data")
    env_l = {e["name"] for e in pod_l["spec"]["containers"][0]["env"]}
    p2.k8s.objs[pvc_path]["metadata"]["annotations"]["kryex/migrated"] = "1794800000"
    after = await p2._own_disk(NAME)
    check("ST3a new person: no disk; older machine not yet copied: its disk (+ saving to storage); once copied: storage",
          new_person is False and legacy is True and "persistentVolumeClaim" in vol_l and "KX_STORE_PREFIX" in env_l and after is False,
          (new_person, legacy, vol_l, after))
    saved = store.BUCKET
    store.BUCKET = ""
    p3 = provider()
    off = await p3._own_disk(NAME)
    pod_off = gke._pod_doc(NAME, "web", own_disk=True)
    store.BUCKET = saved
    check("ST3b storage off -> today's disk, no storage settings", off is True
          and not any(e["name"].startswith("KX_STORE") for e in pod_off["spec"]["containers"][0]["env"]), off)

    print("[ST4] migration mark")
    p4 = provider()
    p4.k8s.objs[pvc_path] = {"metadata": {"annotations": {}}}
    import machines as M
    uid = "user-1"
    name = M.machine_name(uid)
    pvc_u = f"/api/v1/namespaces/machines/persistentvolumeclaims/{name}-data"
    p4.k8s.objs[pvc_u] = {"metadata": {"annotations": {}}}
    await p4.note_store(uid, {"store": {"migrated": False}})
    none_yet = list(p4.k8s.patches)
    await p4.note_store(uid, {"store": {"migrated": True}})
    check("ST4 marked only after a complete copy; only an annotation (nothing deleted)",
          none_yet == [] and len(p4.k8s.patches) == 1 and p4.k8s.patches[0][0] == pvc_u
          and list(p4.k8s.patches[0][1]["metadata"]["annotations"]) == ["kryex/migrated"], p4.k8s.patches)

    # ST5 a key is never cut from a nearly expired broker credential (2026-11-17: 4-minute keys -> a request per file)
    import datetime as _dt

    class FakeSource:
        def __init__(self, left_s):
            self.expiry = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=left_s)).replace(tzinfo=None)
            self.refreshed = 0
        @property
        def valid(self):
            return self.expiry > _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)
        def refresh(self, _req):
            self.refreshed += 1
            self.expiry = (_dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(seconds=3600)).replace(tzinfo=None)

    class FakeDown:
        def __init__(self, source_credentials, credential_access_boundary):
            self.src = source_credentials; self.token = None; self.expiry = None
        def refresh(self, _req):
            self.token = "down-tok"; self.expiry = self.src.expiry     # a downscoped key ends with its source

    import importlib
    real_store = importlib.reload(store)                 # the real storage_key (ST1 swapped in a fake)
    real_src, real_down = real_store._source_creds, real_store.downscoped.Credentials
    try:
        store.downscoped.Credentials = FakeDown
        near = FakeSource(240)
        async def src_near(): return near
        store._source_creds = src_near
        k_near = await real_store.storage_key(NAME)
        fresh = FakeSource(3000)
        async def src_fresh(): return fresh
        store._source_creds = src_fresh
        k_fresh = await real_store.storage_key(NAME)
    finally:
        store._source_creds, store.downscoped.Credentials = real_src, real_down
    check("ST5 a broker credential with 4 min left is refreshed first: the key gets ~1 h; a fresh one is used as is",
          near.refreshed == 1 and k_near["expires_in"] > 3000 and fresh.refreshed == 0 and 2900 < k_fresh["expires_in"] <= 3000,
          (near.refreshed, k_near, fresh.refreshed, k_fresh))


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
