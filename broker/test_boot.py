"""One-time boot codes instead of secrets in the machine's pod -- test [BT] (broker/gke.py, app.py /api/machine/boot).

    python broker/test_boot.py

  BT1 the pod spec carries only SANDBOX_BOOT (+ KX_BOOT_URL, KX_MACHINE): no reference to the token or data key, no
      SA token mounted, restartPolicy Never; the legacy fallback pod (an older image) still gets them the old way
  BT2 the boot Secret holds a hash and an expiry, never the code itself; each pod start makes a fresh code
  BT3 the right code -> the machine's token and data key, once; a replay -> refused
  BT4 a wrong code, another machine's name, a bad name -> refused (and the right code still works afterwards)
  BT5 an expired code -> refused, and used up
  BT6 two trades of one code at the same time -> exactly one wins (resourceVersion precondition)
  BT7 the route: from the machines' address -> secrets (no-store); from elsewhere / with a browser Origin -> 403;
      production with no address list -> 403; a used code -> 403
"""
import asyncio, base64, copy, json, os, sys, time
os.environ.setdefault("BROKER_MODE", "dev")
os.environ.setdefault("SANDBOX_IMAGE", "img:new")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


class FakeK8s:
    """Secrets in memory, with resourceVersion and delete preconditions like the API server."""
    def __init__(self):
        self.objs, self.rv = {}, 100

    async def req(self, method, path, body=None, ok=None):
        await asyncio.sleep(0)
        key = path.split("/namespaces/")[1] if "/namespaces/" in path else path
        if method == "GET":
            o = self.objs.get(key)
            return (200, copy.deepcopy(o)) if o else (404, {})
        if method == "POST":
            name = body["metadata"]["name"]
            k = key.rstrip("/") + "/" + name
            if k in self.objs:
                return 409, {}
            self.rv += 1
            o = copy.deepcopy(body); o["metadata"]["resourceVersion"] = str(self.rv)
            self.objs[k] = o
            return 201, o
        if method == "DELETE":
            o = self.objs.get(key)
            if not o:
                return 404, {}
            want = ((body or {}).get("preconditions") or {}).get("resourceVersion")
            if want and want != o["metadata"]["resourceVersion"]:
                return 409, {}
            del self.objs[key]
            return 200, {}
        return 405, {}


async def main():
    import gke, store
    import app as A
    k = FakeK8s()
    p = gke.GKEProvider.__new__(gke.GKEProvider)
    p.k8s = k
    name = "kxm-" + "a" * 20
    other = "kxm-" + "b" * 20
    for n in (name, other):
        await k.req("POST", "/api/v1/namespaces/machines/secrets", gke._secret_doc(n, {
            "token": f"tok-{n[-1]}", "data_key": f"key-{n[-1]}", "device_id": f"dev-{n[-1]}"}))

    # BT1
    boot = await p._new_boot(name)
    doc = gke._pod_doc(name, "web.x", own_disk=False, size="chat", boot=boot)
    c = doc["spec"]["containers"][0]
    env = {e["name"]: e for e in c["env"]}
    refs = [e["valueFrom"]["secretKeyRef"]["key"] for e in c["env"] if "valueFrom" in e]
    blob = json.dumps(doc)
    legacy = gke._pod_doc(name, "web.x", image="img:old", legacy=True)
    lrefs = [e["valueFrom"]["secretKeyRef"]["key"] for e in legacy["spec"]["containers"][0]["env"] if "valueFrom" in e]
    check("BT1 pod: only SANDBOX_BOOT (+ KX_BOOT_URL, KX_MACHINE); no token / data key; no SA token; Never; "
          "legacy fallback pod: the old way",
          env.get("SANDBOX_BOOT", {}).get("value") == boot and env["KX_BOOT_URL"]["value"].endswith("/api/machine/boot")
          and env["KX_MACHINE"]["value"] == name and refs == ["device_id"] and "SANDBOX_TOKEN" not in blob
          and "SANDBOX_DATA_KEY" not in blob and "tok-a" not in blob and doc["spec"]["automountServiceAccountToken"] is False
          and doc["spec"]["restartPolicy"] == "Never" and sorted(lrefs) == ["data_key", "device_id", "token"],
          (sorted(env), refs, lrefs))

    # BT2
    bs = k.objs[f"machines/secrets/{name}-boot"]
    data = {kk: base64.b64decode(v).decode() for kk, v in bs["data"].items()}
    boot2 = await p._new_boot(name)
    check("BT2 the boot Secret: a hash and an expiry, never the code; each pod start a fresh code (the old one gone)",
          set(data) == {"hash", "exp"} and boot not in json.dumps(bs) and int(data["exp"]) > time.time() + 500
          and boot2 != boot and await p.boot_exchange(name, boot) is None, data)

    # BT3
    got = await p.boot_exchange(name, boot2)
    again = await p.boot_exchange(name, boot2)
    check("BT3 the right code -> token + data key, once; a replay -> refused",
          got == {"token": "tok-a", "data_key": "key-a"} and again is None, (got, again))

    # BT4
    boot3 = await p._new_boot(name)
    wrong = [await p.boot_exchange(name, "nope"), await p.boot_exchange(other, boot3),
             await p.boot_exchange("../secrets/x", boot3), await p.boot_exchange(name, "")]
    still = await p.boot_exchange(name, boot3)
    check("BT4 wrong code / another machine / bad name / empty -> refused; the right code still works after",
          wrong == [None, None, None, None] and still and still["token"] == "tok-a", (wrong, still))

    # BT5
    gke.BOOT_TTL_S = -1
    boot4 = await p._new_boot(name)
    gke.BOOT_TTL_S = 600
    exp = await p.boot_exchange(name, boot4)
    check("BT5 an expired code -> refused, and used up", exp is None and f"machines/secrets/{name}-boot" not in k.objs, exp)

    # BT6
    boot5 = await p._new_boot(name)
    res = await asyncio.gather(*[p.boot_exchange(name, boot5) for _ in range(5)])
    check("BT6 five trades of one code at once -> exactly one wins", sum(1 for r in res if r) == 1, res)

    # BT7: the route
    from aiohttp.test_utils import TestClient, TestServer
    A.machines = p
    boot6 = await p._new_boot(name)
    cl = TestClient(TestServer(A.build_app()))
    await cl.start_server()
    try:
        hdr = {"Authorization": f"Bearer {boot6}", "X-Kryex-Machine": name}
        A.MACHINE_EGRESS_IPS = {"136.85.44.205"}
        r_out = await cl.post("/api/machine/boot", headers=hdr)
        A.MACHINE_EGRESS_IPS = {"127.0.0.1"}
        r_origin = await cl.post("/api/machine/boot", headers={**hdr, "Origin": "https://evil.example"})
        r_ok = await cl.post("/api/machine/boot", headers=hdr)
        j_ok = await r_ok.json()
        r_used = await cl.post("/api/machine/boot", headers=hdr)
        A.MACHINE_EGRESS_IPS = set(); prod = A.PROD; A.PROD = True
        boot7 = await p._new_boot(name)
        r_prod = await cl.post("/api/machine/boot", headers={**hdr, "Authorization": f"Bearer {boot7}"})
        A.PROD = prod
        check("BT7 route: machines' address -> secrets (no-store); elsewhere / browser Origin / used / prod with no "
              "list -> 403",
              r_out.status == 403 and r_origin.status == 403 and r_ok.status == 200 and j_ok.get("token") == "tok-a"
              and r_ok.headers.get("Cache-Control") == "no-store" and r_used.status == 403 and r_prod.status == 403,
              (r_out.status, r_origin.status, r_ok.status, r_used.status, r_prod.status))
    finally:
        await cl.close()


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
