"""A machine on an older image is replaced by this release's only when nothing is using it -- test [UP].

    python broker/test_upgrade.py

  UP1 same image: kept, never asked
  UP2 older image, may_upgrade says yes: the pod is deleted and created again with this release's image (disk kept)
  UP3 older image, may_upgrade says no / raises: kept as it is
  UP4 no may_upgrade (other callers): kept
  UP5 upgrade_check: another open tab -> no; machine reports a tab attached or recent work -> no; quiet -> yes;
      an older image's status (no 'clients') -> yes only when the broker has no other tab; no answer -> no
"""
import asyncio, os, sys
os.environ.setdefault("SANDBOX_IMAGE", "repo/sandbox:new")
os.environ.setdefault("GKE_ENDPOINT", "https://k8s.invalid")
os.environ.setdefault("GKE_CA", "")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import gke

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {detail}")


class FakeK8s:
    def __init__(self, image):
        self.pod = {"metadata": {"name": "m"}, "spec": {"containers": [{"image": image}]},
                    "status": {"phase": "Running", "podIP": "10.0.0.5",
                               "conditions": [{"type": "Ready", "status": "True"}]}}
        self.calls = []
        self.secret = {"token": "dG9r", "device_id": "ZGV2", "data_key": "aw=="}   # base64

    async def req(self, method, path, body=None):
        self.calls.append((method, path.split("?")[0].rsplit("/", 2)[-2]))
        if "/secrets/" in path and method == "GET":
            return 200, {"data": self.secret}
        if "/pods/" in path and method == "GET":
            return (200, self.pod) if self.pod else (404, {})
        if "/pods/" in path and method == "DELETE":
            self.pod = None
            return 200, {}
        if path.endswith("/pods") and method == "POST":
            self.pod = {"metadata": {"name": body["metadata"]["name"]}, "spec": body["spec"],
                        "status": {"phase": "Running", "podIP": "10.0.0.9",
                                   "conditions": [{"type": "Ready", "status": "True"}]}}
            return 201, {}
        if "persistentvolumeclaims" in path:
            return 200, {}
        if "fieldSelector" in path or path.endswith("/pods"):
            return 200, {"items": []}
        return 200, {}


def provider(image):
    p = gke.GKEProvider.__new__(gke.GKEProvider)
    p.k8s, p.locks = FakeK8s(image), {}
    return p


async def main():
    gke.IMAGE = "repo/sandbox:new"
    asked = []
    async def yes(ep): asked.append(ep.ws_url); return True
    async def no(ep): asked.append(ep.ws_url); return False
    async def boom(ep): raise RuntimeError("no answer")

    p = provider("repo/sandbox:new")
    ep = await p.ensure("u1", lambda d: "v", may_upgrade=yes)
    check("UP1 same image: kept, not asked", not asked and ep.ws_url == "ws://10.0.0.5:8080"
          and not any(m == "DELETE" for m, _ in p.k8s.calls), p.k8s.calls)

    p = provider("repo/sandbox:old")
    ep = await p.ensure("u1", lambda d: "v", may_upgrade=yes)
    deleted = [c for c in p.k8s.calls if c[0] == "DELETE"]
    check("UP2 older image + yes: asked with the running machine, deleted, created with the new image",
          asked == ["ws://10.0.0.5:8080"] and len(deleted) == 1 and deleted[0][1] == "pods"
          and p.k8s.pod["spec"]["containers"][0]["image"] == "repo/sandbox:new" and ep.ws_url == "ws://10.0.0.9:8080"
          and not any(c[1] == "persistentvolumeclaims" and c[0] == "DELETE" for c in p.k8s.calls), (asked, p.k8s.calls))

    for name, fn in (("no", no), ("raises", boom)):
        p = provider("repo/sandbox:old")
        ep = await p.ensure("u1", lambda d: "v", may_upgrade=fn)
        check(f"UP3 older image + {name}: kept", ep.ws_url == "ws://10.0.0.5:8080"
              and not any(m == "DELETE" for m, _ in p.k8s.calls), p.k8s.calls)

    p = provider("repo/sandbox:old")
    ep = await p.ensure("u1", lambda d: "v")
    check("UP4 no may_upgrade: kept", ep.ws_url == "ws://10.0.0.5:8080" and not any(m == "DELETE" for m, _ in p.k8s.calls))

    # UP5: the broker's decision
    os.environ.setdefault("BROKER_MODE", "dev")
    import app as A
    answers = {}
    async def fake_control(endpoint, payload, timeout=90):
        a = answers["v"]
        if isinstance(a, Exception):
            raise a
        return a
    A.machine_control = fake_control
    cases = [
        ("another tab open through the broker", {"clients": 0, "quiet_s": 999}, 2, 1, False),
        ("a tab attached to the machine", {"clients": 1, "quiet_s": 999}, 0, 0, False),
        ("the agent worked in the last minute", {"clients": 0, "quiet_s": 20}, 0, 0, False),
        ("quiet, no one attached", {"clients": 0, "quiet_s": 300, "signed_in": True}, 0, 0, True),
        ("this tab only (ws path)", {"clients": 0, "quiet_s": 300}, 1, 1, True),
        ("older image status, no other tab", {"signed_in": True, "user_id": "u"}, 0, 0, True),
        ("older image status, another tab", {"signed_in": True, "user_id": "u"}, 1, 0, False),
        ("no reply", {"ok": False, "kind": "no_reply"}, 0, 0, False),
    ]
    for label, ans, open_tabs, own, want in cases:
        answers["v"] = ans
        A.open_ws.clear()
        if open_tabs:
            A.open_ws["u5"] = open_tabs
        got = await A.upgrade_check("u5", own)(gke.Endpoint(ws_url="ws://x", token="t"))
        check(f"UP5 {label} -> {'replace' if want else 'keep'}", got is want, got)
    answers["v"] = RuntimeError("down")
    try:
        await A.upgrade_check("u5", 0)(gke.Endpoint(ws_url="ws://x", token="t")); raised = False
    except RuntimeError:
        raised = True
    check("UP5 an error reaches ensure(), which keeps the machine (UP3)", raised)


asyncio.run(main())
print("ALL PASS" if not FAIL else f"{FAIL} FAILED")
sys.exit(1 if FAIL else 0)
