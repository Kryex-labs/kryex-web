"""A machine on an older image is replaced by this release's only when nothing is using it -- test [UP].

    python broker/test_upgrade.py

  UP1 same image: kept, never asked
  UP2 older image, may_upgrade says yes: the pod is deleted and created again with this release's image (disk kept)
  UP3 older image, may_upgrade says no / raises: kept as it is
  UP4 no may_upgrade (other callers): kept
  UP5 upgrade_check: another open tab -> no; machine reports a tab attached or recent work -> no; quiet -> yes;
      an older image's status (no 'clients') -> yes only after 10 minutes with no tab here; no answer -> no
  UP6 at most one attempt per machine and image version
  UP7 a new image that fails to start: back to the old image, marked, logged; no broker tries that image again
  UP8 the endpoint says when the machine was replaced (also read back from the pod on another broker)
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
        self.fail_image = None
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
            img = body["spec"]["containers"][0]["image"]
            bad = img == self.fail_image
            self.pod = {"metadata": {"name": body["metadata"]["name"], "annotations": body["metadata"].get("annotations") or {}},
                        "spec": body["spec"],
                        "status": {"phase": "Failed" if bad else "Running", "podIP": "10.0.0.9",
                                   "conditions": [] if bad else [{"type": "Ready", "status": "True"}]}}
            return 201, {}
        if "persistentvolumeclaims" in path:
            return 200, {}
        if "fieldSelector" in path or path.endswith("/pods"):
            return 200, {"items": []}
        return 200, {}


def provider(image):
    p = gke.GKEProvider.__new__(gke.GKEProvider)
    p.k8s, p.locks, p.tried, p.updated_at = FakeK8s(image), {}, set(), {}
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
    deleted = [c for c in p.k8s.calls if c[0] == "DELETE" and c[1] != "secrets"]   # (the old boot code goes too)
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

    # UP6: one attempt per image version
    p = provider("repo/sandbox:old")
    asked.clear()
    await p.ensure("u1", lambda d: "v", may_upgrade=yes)
    p.k8s.pod["spec"]["containers"][0]["image"] = "repo/sandbox:old"          # (as if it were old again)
    await p.ensure("u1", lambda d: "v", may_upgrade=yes)
    check("UP6 a second visit doesn't try the same image again", len(asked) == 1, asked)

    # UP7: the new image fails to start
    p = provider("repo/sandbox:old")
    p.k8s.fail_image = "repo/sandbox:new"
    import logging, io
    buf = io.StringIO(); h = logging.StreamHandler(buf); logging.getLogger("broker.gke").addHandler(h)
    gke_wait = p._wait_ready
    async def quick_wait(name, timeout=240): return await gke_wait(name, timeout=2)
    p._wait_ready = quick_wait
    ep = await p.ensure("u1", lambda d: "v", may_upgrade=yes)
    pod = p.k8s.pod
    check("UP7a back on the old image, marked upgrade-failed for this image, logged loudly",
          pod["spec"]["containers"][0]["image"] == "repo/sandbox:old"
          and pod["metadata"]["annotations"].get("kryex/upgrade-failed") == "repo/sandbox:new"
          and pod["status"]["phase"] == "Running" and "machine_upgrade_failed" in buf.getvalue(), (pod, buf.getvalue()[:300]))
    p2 = provider("repo/sandbox:old"); p2.k8s.pod = pod
    asked.clear()
    await p2.ensure("u1", lambda d: "v", may_upgrade=yes)
    check("UP7b another broker sees the mark and doesn't try again", not asked, asked)

    # UP8: when it was replaced
    p = provider("repo/sandbox:old")
    ep = await p.ensure("u1", lambda d: "v", may_upgrade=yes)
    ann = p.k8s.pod["metadata"]["annotations"]
    p3 = provider("repo/sandbox:new"); p3.k8s.pod = p.k8s.pod
    ep3 = await p3.ensure("u1", lambda d: "v")
    check("UP8 updated_at on the endpoint, here and on another broker",
          ep.updated_at > 0 and abs(float(ann["kryex/updated-at"]) - ep.updated_at) < 1 and ep3.updated_at == ep.updated_at,
          (ep.updated_at, ann, ep3.updated_at))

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
    import time as _t
    A.BROKER_STARTED = _t.time() - 3600
    for label, ans, open_tabs, own, want in cases:
        answers["v"] = ans
        A.open_ws.clear(); A.last_tab.clear()
        if open_tabs:
            A.open_ws["u5"] = open_tabs
        got = await A.upgrade_check("u5", own)(gke.Endpoint(ws_url="ws://x", token="t"))
        check(f"UP5 {label} -> {'replace' if want else 'keep'}", got is want, got)
    answers["v"] = {"signed_in": True, "user_id": "u"}
    A.open_ws.clear(); A.last_tab["u5"] = _t.time() - 120
    got = await A.upgrade_check("u5", 0)(gke.Endpoint(ws_url="ws://x", token="t"))
    check("UP5 older image, a tab here 2 minutes ago -> keep (a job may still run)", got is False, got)
    A.last_tab.clear(); A.BROKER_STARTED = _t.time() - 30
    got = await A.upgrade_check("u5", 0)(gke.Endpoint(ws_url="ws://x", token="t"))
    check("UP5 older image, broker started 30 s ago (unknown history) -> keep", got is False, got)
    A.BROKER_STARTED = _t.time() - 3600
    A.UPGRADE_ONLY = {"canary-uid"}
    check("UP9 rollout list: only listed people get replacement", A.upgrade_for("canary-uid", 0) is not None
          and A.upgrade_for("someone-else", 0) is None)
    A.UPGRADE_ONLY = set()
    check("UP9b empty list: everyone", A.upgrade_for("someone-else", 0) is not None)
    answers["v"] = RuntimeError("down")
    try:
        await A.upgrade_check("u5", 0)(gke.Endpoint(ws_url="ws://x", token="t")); raised = False
    except RuntimeError:
        raised = True
    check("UP5 an error reaches ensure(), which keeps the machine (UP3)", raised)


asyncio.run(main())
print("ALL PASS" if not FAIL else f"{FAIL} FAILED")
sys.exit(1 if FAIL else 0)
