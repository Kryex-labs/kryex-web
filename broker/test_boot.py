"""One-time boot codes instead of secrets in the machine's pod -- test [BT] (broker/gke.py, app.py /api/machine/boot).

    python broker/test_boot.py

  BT1 the pod spec carries only SANDBOX_BOOT (+ KX_BOOT_URL, KX_BOOT_GEN, KX_MACHINE): no reference to the token or data
      key, no SA token mounted, restartPolicy Never; the legacy fallback pod (an older image) still gets them the old way
  BT2 each start's code lives in its OWN Secret (<name>-boot-<gen>, labelled): a hash and an expiry (30 min), never the
      code; another start's code is left alone
  BT3 the right code -> the machine's token and data key, once; a replay -> refused
  BT4 a wrong code, another machine's name, a bad name, a wrong / malformed gen -> refused (the right one still works)
  BT5 an expired code -> refused, and used up
  BT6 two trades of one code at the same time -> exactly one wins (resourceVersion precondition)
  BT7 the route: from the machines' address -> secrets (no-store), with the gen header; from elsewhere / with a browser
      Origin -> 403; production with no address list -> 403; a used code -> 403
  BT8 THE 2026-11-21 RACE: two broker instances start the same machine at once -> one pod, and ITS code still trades
      (the loser's code is dropped, never written over the winner's); after a create no other unused code stays valid
  BT9 codes of earlier starts that expired are cleaned up on the next start (the older broker's shared slot too)
  BT10 a pod started by an older broker (no gen) still trades through the shared <name>-boot
  BT11 a machine that stops while starting is started afresh ONCE in the same request (new code); a second failure
       is reported, never looped
"""
import asyncio, base64, copy, json, os, sys, time
from urllib.parse import unquote
os.environ.setdefault("BROKER_MODE", "dev")
os.environ["KRYEX_WEB_CODE"] = "on"        # the machine rules are kept and tested for the day Code on the web returns (off: test_code_off.py)
os.environ.setdefault("SANDBOX_IMAGE", "img:new")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

PASS = FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")


class FakeK8s:
    """Secrets and pods in memory, with resourceVersion, delete preconditions and label-selector lists like the API
    server. on_pod(doc) may set a created pod's status."""
    def __init__(self):
        self.objs, self.rv, self.on_pod, self.pod_posts = {}, 100, None, []

    async def req(self, method, path, body=None, ok=None):
        await asyncio.sleep(0)
        key = path.split("/namespaces/")[1] if "/namespaces/" in path else path
        if method == "GET" and "?labelSelector=" in key:
            base, sel = key.split("?labelSelector=", 1)
            lk, lv = unquote(sel).split("=", 1)
            items = [copy.deepcopy(o) for k, o in self.objs.items() if k.startswith(base + "/")
                     and (o["metadata"].get("labels") or {}).get(lk) == lv]
            return 200, {"items": items}
        key = key.split("?", 1)[0]
        if method == "GET":
            o = self.objs.get(key)
            return (200, copy.deepcopy(o)) if o else (404, {})
        if method == "POST":
            name = body["metadata"]["name"]
            k = key.rstrip("/") + "/" + name
            if body.get("kind") == "Pod":
                self.pod_posts.append(name)
            if k in self.objs:
                return 409, {}
            self.rv += 1
            o = copy.deepcopy(body); o["metadata"]["resourceVersion"] = str(self.rv)
            if body.get("kind") == "Pod" and self.on_pod:
                o["status"] = self.on_pod(o)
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


def boots(k, name):
    return sorted(x for x in k.objs if x.startswith(f"machines/secrets/{name}-boot"))


def pod_env(k, name):
    pod = k.objs.get(f"machines/pods/{name}") or {}
    return {e["name"]: e.get("value") for e in ((pod.get("spec") or {}).get("containers") or [{}])[0].get("env", [])}


async def main():
    import gke, store
    import app as A
    k = FakeK8s()
    p = gke.GKEProvider.__new__(gke.GKEProvider)
    p.k8s = k
    p.locks, p.tried, p.updated_at = {}, set(), {}
    name = "kxm-" + "a" * 20
    other = "kxm-" + "b" * 20
    for n in (name, other):
        await k.req("POST", "/api/v1/namespaces/machines/secrets", gke._secret_doc(n, {
            "token": f"tok-{n[-1]}", "data_key": f"key-{n[-1]}", "device_id": f"dev-{n[-1]}"}))

    # BT1
    boot, gen = await p._new_boot(name)
    doc = gke._pod_doc(name, "web.x", own_disk=False, size="chat", boot=boot, boot_gen=gen)
    c = doc["spec"]["containers"][0]
    env = {e["name"]: e for e in c["env"]}
    refs = [e["valueFrom"]["secretKeyRef"]["key"] for e in c["env"] if "valueFrom" in e]
    blob = json.dumps(doc)
    legacy = gke._pod_doc(name, "web.x", image="img:old", legacy=True)
    lrefs = [e["valueFrom"]["secretKeyRef"]["key"] for e in legacy["spec"]["containers"][0]["env"] if "valueFrom" in e]
    check("BT1 pod: only SANDBOX_BOOT (+ KX_BOOT_URL, KX_BOOT_GEN, KX_MACHINE); no token / data key; no SA token; Never; "
          "legacy fallback pod: the old way",
          env.get("SANDBOX_BOOT", {}).get("value") == boot and env["KX_BOOT_URL"]["value"].endswith("/api/machine/boot")
          and env["KX_BOOT_GEN"]["value"] == gen and len(gen) == 12
          and env["KX_MACHINE"]["value"] == name and refs == ["device_id"] and "SANDBOX_TOKEN" not in blob
          and "SANDBOX_DATA_KEY" not in blob and "tok-a" not in blob and doc["spec"]["automountServiceAccountToken"] is False
          and doc["spec"]["restartPolicy"] == "Never" and sorted(lrefs) == ["data_key", "device_id", "token"],
          (sorted(env), refs, lrefs))

    # BT2
    bs = k.objs[f"machines/secrets/{name}-boot-{gen}"]
    data = {kk: base64.b64decode(v).decode() for kk, v in bs["data"].items()}
    boot2, gen2 = await p._new_boot(name)
    check("BT2 each start's code in its own labelled Secret: a hash and a 30-minute expiry, never the code; another "
          "start's code left alone",
          set(data) == {"hash", "exp"} and boot not in json.dumps(bs) and int(data["exp"]) > time.time() + 1700
          and bs["metadata"]["labels"].get(gke.BOOT_LABEL) == name and gen2 != gen and boot2 != boot
          and f"machines/secrets/{name}-boot-{gen}" in k.objs, data)

    # BT3
    got = await p.boot_exchange(name, boot2, gen2)
    again = await p.boot_exchange(name, boot2, gen2)
    check("BT3 the right code -> token + data key, once; a replay -> refused",
          got == {"token": "tok-a", "data_key": "key-a"} and again is None, (got, again))

    # BT4
    boot3, gen3 = await p._new_boot(name)
    wrong = [await p.boot_exchange(name, "nope", gen3), await p.boot_exchange(other, boot3, gen3),
             await p.boot_exchange("../secrets/x", boot3, gen3), await p.boot_exchange(name, "", gen3),
             await p.boot_exchange(name, boot3, gen), await p.boot_exchange(name, boot3, "../../x"),
             await p.boot_exchange(name, boot3, "")]
    still = await p.boot_exchange(name, boot3, gen3)
    check("BT4 wrong code / another machine / bad name / empty / another start's gen / malformed gen / no gen -> refused; "
          "the right one still works after", wrong == [None] * 7 and still and still["token"] == "tok-a", (wrong, still))

    # BT5
    gke.BOOT_TTL_S = -1
    boot4, gen4 = await p._new_boot(name)
    gke.BOOT_TTL_S = 1800
    exp = await p.boot_exchange(name, boot4, gen4)
    check("BT5 an expired code -> refused, and used up", exp is None and f"machines/secrets/{name}-boot-{gen4}" not in k.objs, exp)

    # BT6
    boot5, gen5 = await p._new_boot(name)
    res = await asyncio.gather(*[p.boot_exchange(name, boot5, gen5) for _ in range(5)])
    check("BT6 five trades of one code at once -> exactly one wins", sum(1 for r in res if r) == 1, res)

    # BT7: the route
    from aiohttp.test_utils import TestClient, TestServer
    A.machines = p
    boot6, gen6 = await p._new_boot(name)
    cl = TestClient(TestServer(A.build_app()))
    await cl.start_server()
    try:
        hdr = {"Authorization": f"Bearer {boot6}", "X-Kryex-Machine": name, "X-Kryex-Boot-Gen": gen6}
        A.MACHINE_EGRESS_IPS = {"136.85.44.205"}
        r_out = await cl.post("/api/machine/boot", headers=hdr)
        A.MACHINE_EGRESS_IPS = {"127.0.0.1"}
        r_origin = await cl.post("/api/machine/boot", headers={**hdr, "Origin": "https://evil.example"})
        r_ok = await cl.post("/api/machine/boot", headers=hdr)
        j_ok = await r_ok.json()
        r_used = await cl.post("/api/machine/boot", headers=hdr)
        A.MACHINE_EGRESS_IPS = set(); prod = A.PROD; A.PROD = True
        boot7, gen7 = await p._new_boot(name)
        r_prod = await cl.post("/api/machine/boot", headers={**hdr, "Authorization": f"Bearer {boot7}", "X-Kryex-Boot-Gen": gen7})
        A.PROD = prod
        check("BT7 route: machines' address + gen header -> secrets (no-store); elsewhere / browser Origin / used / prod "
              "with no list -> 403",
              r_out.status == 403 and r_origin.status == 403 and r_ok.status == 200 and j_ok.get("token") == "tok-a"
              and r_ok.headers.get("Cache-Control") == "no-store" and r_used.status == 403 and r_prod.status == 403,
              (r_out.status, r_origin.status, r_ok.status, r_used.status, r_prod.status))
    finally:
        await cl.close()

    # the machine-creation path, with the cluster's other calls stubbed
    async def zero():
        return 0
    async def no_disk(n):
        return False
    async def gone(n, timeout=30):
        k.objs.pop(f"machines/pods/{n}", None)
    p._running_count = zero
    p._own_disk = no_disk
    p._wait_gone = gone
    ready = lambda o: {"phase": "Running", "podIP": "10.0.0.9", "conditions": [{"type": "Ready", "status": "True"}]}

    # BT8: the race
    for x in boots(k, name):
        del k.objs[x]
    k.on_pod = ready
    await asyncio.gather(p._create(name, "web.x", "code"), p._create(name, "web.x", "code"))
    env8 = pod_env(k, name)
    left = boots(k, name)
    won = await p.boot_exchange(name, env8.get("SANDBOX_BOOT", ""), env8.get("KX_BOOT_GEN", ""))
    check("BT8 two instances start the same machine at once -> one pod, its code trades; the loser's code is gone",
          k.pod_posts.count(name) == 2 and won and won.get("token") == "tok-a"
          and left == [f"machines/secrets/{name}-boot-{env8.get('KX_BOOT_GEN')}"], (k.pod_posts, left, won))
    del k.objs[f"machines/pods/{name}"]
    _, stale = await p._new_boot(name)                      # an unused code from some earlier attempt
    await p._create(name, "web.x", "code")
    env8b = pod_env(k, name)
    check("BT8b after a create, no other unused code of that machine stays valid",
          boots(k, name) == [f"machines/secrets/{name}-boot-{env8b.get('KX_BOOT_GEN')}"] and stale != env8b.get("KX_BOOT_GEN"),
          boots(k, name))
    del k.objs[f"machines/pods/{name}"]

    # BT9: expired leftovers cleaned up
    for x in boots(k, name):
        del k.objs[x]
    gke.BOOT_TTL_S = -1
    _, old_gen = await p._new_boot(name)
    gke.BOOT_TTL_S = 1800
    await k.req("POST", "/api/v1/namespaces/machines/secrets",
                gke._secret_doc(f"{name}-boot", {"hash": "x", "exp": str(int(time.time()) - 5)}))
    _, new_gen = await p._new_boot(name)
    check("BT9 expired codes of earlier starts (and the older broker's expired shared slot) are cleaned up",
          boots(k, name) == [f"machines/secrets/{name}-boot-{new_gen}"], boots(k, name))

    # BT10: a pod from an older broker
    legacy_code = "legacy-code-123"
    await k.req("POST", "/api/v1/namespaces/machines/secrets",
                gke._secret_doc(f"{name}-boot", {"hash": gke._boot_hash(legacy_code), "exp": str(int(time.time()) + 600)}))
    got10 = await p.boot_exchange(name, legacy_code, "")
    check("BT10 a pod started by an older broker (no gen) still trades through the shared <name>-boot",
          got10 and got10.get("token") == "tok-a", got10)

    # BT11: self-healing start
    for x in boots(k, name):
        del k.objs[x]
    k.pod_posts.clear()
    starts = {"n": 0}
    def first_fails(o):
        starts["n"] += 1
        return {"phase": "Failed"} if starts["n"] == 1 else ready(o)
    k.on_pod = first_fails
    gke.machine_name = lambda uid: name
    ep = await p.ensure("u-1", lambda dev: "web.x", size="code")
    check("BT11 a machine that stops while starting is started afresh once, in the same request (a fresh code)",
          ep and ep.ws_url == "ws://10.0.0.9:8080" and k.pod_posts.count(name) == 2 and len(boots(k, name)) == 1,
          (k.pod_posts, boots(k, name), ep))
    del k.objs[f"machines/pods/{name}"]
    k.pod_posts.clear()
    k.on_pod = lambda o: {"phase": "Failed"}
    try:
        await p.ensure("u-1", lambda dev: "web.x", size="code")
        failed = None
    except RuntimeError as e:
        failed = str(e)
    check("BT11b failing twice -> reported (the machine stopped while starting), never looped",
          failed and "stopped while starting" in failed and k.pod_posts.count(name) == 2, (failed, k.pod_posts))


asyncio.run(main())
print(f"\n{PASS} passed, {FAIL} failed")
print("ALL PASS" if not FAIL else "FAILURES")
sys.exit(1 if FAIL else 0)
