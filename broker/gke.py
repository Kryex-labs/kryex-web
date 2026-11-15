"""Production cloud machines on GKE Autopilot (docs/ARCHITECTURE.md, docs/SECURITY.md).

Per person, in namespace `machines`:
  Secret  kxm-…        token, data_key, device_id (created once, kept)
  PVC     kxm-…-data   their saved data (/data): kept until they delete it
  Pod     kxm-…        gVisor sandbox running sandboxd + the Kryex backend; deleted/recreated freely

The pod stops itself after a quiet spell (sandboxd IDLE_EXIT_S): a finished pod costs nothing, its disk stays.
`ensure` recreates it on the next visit. A cluster-wide cap (MAX_MACHINES) bounds what can run at once.

Talks to the Kubernetes API directly over HTTPS with a Google access token for the broker's own service
account (roles/container.developer on this project) — no kubeconfig, no extra client library.
"""
from __future__ import annotations

import asyncio
import base64
import os
import ssl
import tempfile
import time

import aiohttp
import google.auth
import google.auth.transport.requests

from machines import Endpoint, machine_name, new_secrets

NS = "machines"
IMAGE = os.environ.get("SANDBOX_IMAGE", "")
CLUSTER_ENDPOINT = os.environ.get("GKE_ENDPOINT", "")          # https://<ip>
CLUSTER_CA_B64 = os.environ.get("GKE_CA", "")                    # base64 PEM from `gcloud container clusters describe`
MAX_MACHINES = int(os.environ.get("MAX_MACHINES", "40"))
DISK = os.environ.get("MACHINE_DISK", "10Gi")
STORAGE_CLASS = os.environ.get("MACHINE_STORAGE_CLASS", "standard-rwo")
KRYEX_CLOUD_URL = os.environ.get("KRYEX_CLOUD_URL", "https://auth.kryexlabs.com")


class K8s:
    def __init__(self):
        # userinfo.email: GKE then knows the broker by its service-account EMAIL (which the RBAC binding names);
        # without it the cluster sees only a numeric id and refuses everything.
        self.creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform",
                                                    "https://www.googleapis.com/auth/userinfo.email"])
        ca = tempfile.NamedTemporaryFile(delete=False, suffix=".pem")
        ca.write(base64.b64decode(CLUSTER_CA_B64))
        ca.close()
        self.ssl = ssl.create_default_context(cafile=ca.name)
        self.session: aiohttp.ClientSession | None = None

    async def _token(self) -> str:
        if not self.creds.valid:
            await asyncio.to_thread(self.creds.refresh, google.auth.transport.requests.Request())
        return self.creds.token

    async def req(self, method: str, path: str, body: dict | None = None, ok=(200, 201, 202)) -> tuple[int, dict]:
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        headers = {"Authorization": f"Bearer {await self._token()}", "Content-Type": "application/json"}
        async with self.session.request(method, f"{CLUSTER_ENDPOINT}{path}", json=body, headers=headers,
                                        ssl=self.ssl) as r:
            try:
                j = await r.json(content_type=None)
            except Exception:
                j = {}
            return r.status, (j or {})


def _secret_doc(name: str, s: dict) -> dict:
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "labels": {"app": "kryex-machine"}},
            "type": "Opaque", "data": {k: base64.b64encode(v.encode()).decode() for k, v in s.items()}}


def _pvc_doc(name: str) -> dict:
    return {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
            "metadata": {"name": f"{name}-data", "labels": {"app": "kryex-machine", "kxm": name}},
            "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": STORAGE_CLASS,
                     "resources": {"requests": {"storage": DISK}}}}


def _pod_doc(name: str, app_version: str) -> dict:
    def from_secret(var, key):
        return {"name": var, "valueFrom": {"secretKeyRef": {"name": name, "key": key}}}
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name, "labels": {"app": "kryex-machine", "kxm": name}},
        "spec": {
            "runtimeClassName": "gvisor",                         # GKE Sandbox: a user-space kernel per pod
            "automountServiceAccountToken": False,               # no cluster credentials inside
            "enableServiceLinks": False,
            "restartPolicy": "Never",                            # an idle exit ends the pod (no billing)
            "terminationGracePeriodSeconds": 15,
            "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "machine", "image": IMAGE, "imagePullPolicy": "IfNotPresent",
                "ports": [{"containerPort": 8080}],
                "env": [from_secret("SANDBOX_TOKEN", "token"), from_secret("SANDBOX_DATA_KEY", "data_key"),
                        from_secret("SANDBOX_DEVICE_ID", "device_id"),
                        {"name": "KRYEX_APP_VERSION", "value": app_version},
                        {"name": "KRYEX_CLOUD_URL", "value": KRYEX_CLOUD_URL},
                        {"name": "IDLE_EXIT_S", "value": os.environ.get("IDLE_EXIT_S", "900")}],
                "resources": {"requests": {"cpu": "1", "memory": "2Gi", "ephemeral-storage": "2Gi"},
                              "limits": {"cpu": "1", "memory": "2Gi", "ephemeral-storage": "2Gi"}},
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
                "readinessProbe": {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 1,
                                   "failureThreshold": 120},
                "volumeMounts": [{"name": "data", "mountPath": "/data"}, {"name": "tmp", "mountPath": "/tmp"}],
            }],
            "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": f"{name}-data"}},
                        {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}}],
        },
    }


class GKEProvider:
    def __init__(self):
        if not (IMAGE and CLUSTER_ENDPOINT and CLUSTER_CA_B64):
            raise SystemExit("SANDBOX_IMAGE, GKE_ENDPOINT and GKE_CA must be set for the GKE provider")
        self.k8s = K8s()
        self.locks: dict[str, asyncio.Lock] = {}

    async def _secrets(self, name: str) -> dict:
        st, j = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/secrets/{name}")
        if st == 200:
            return {k: base64.b64decode(v).decode() for k, v in (j.get("data") or {}).items()}
        s = new_secrets()
        st, j = await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/secrets", _secret_doc(name, s))
        if st == 409:                                            # created concurrently by another broker instance
            return await self._secrets(name)
        if st not in (200, 201):
            raise RuntimeError(f"secret create failed: {st} {j.get('message', '')[:200]}")
        return s

    async def _ensure_pvc(self, name: str):
        st, _ = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/persistentvolumeclaims/{name}-data")
        if st == 404:
            st, j = await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/persistentvolumeclaims", _pvc_doc(name))
            if st not in (200, 201, 409):
                raise RuntimeError(f"disk create failed: {st} {j.get('message', '')[:200]}")

    async def _running_count(self) -> int:
        st, j = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/pods?labelSelector=app%3Dkryex-machine"
                                          "&fieldSelector=status.phase%3DRunning")
        return len(j.get("items") or []) if st == 200 else 0

    async def ensure(self, user_id: str, app_version_for, may_upgrade=None) -> Endpoint:
        """The person's machine, started if needed. may_upgrade(endpoint) -> bool: asked when the running machine is on
        an older image than this release; True replaces it now (its disk, /data, stays). Without it, a machine keeps
        its image until it stops by itself."""
        name = machine_name(user_id)
        lock = self.locks.setdefault(name, asyncio.Lock())
        async with lock:
            secrets = await self._secrets(name)
            st, pod = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/pods/{name}")
            phase = (pod.get("status") or {}).get("phase") if st == 200 else None
            image = ((pod.get("spec") or {}).get("containers") or [{}])[0].get("image") if st == 200 else None
            ip0 = (pod.get("status") or {}).get("podIP") if st == 200 else None
            if (may_upgrade and phase == "Running" and image and image != IMAGE and ip0
                    and not pod.get("metadata", {}).get("deletionTimestamp")):
                try:
                    replace = await may_upgrade(Endpoint(ws_url=f"ws://{ip0}:8080", token=secrets["token"],
                                                         device_id=secrets["device_id"]))
                except Exception:
                    replace = False
                if replace:
                    await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/pods/{name}?gracePeriodSeconds=5")
                    await self._wait_gone(name, timeout=60)
                    st, phase = 404, None
            if phase in ("Succeeded", "Failed") or (st == 200 and pod.get("metadata", {}).get("deletionTimestamp")):
                await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/pods/{name}?gracePeriodSeconds=0")
                await self._wait_gone(name)
                st = 404
            if st == 404:
                if await self._running_count() >= MAX_MACHINES:
                    raise CapacityError("Kryex web is at capacity right now. Please try again in a few minutes.")
                await self._ensure_pvc(name)
                st, j = await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/pods",
                                           _pod_doc(name, app_version_for(secrets["device_id"])))
                if st not in (200, 201, 409):
                    raise RuntimeError(f"machine create failed: {st} {j.get('message', '')[:200]}")
            ip = await self._wait_ready(name)
        return Endpoint(ws_url=f"ws://{ip}:8080", token=secrets["token"], device_id=secrets["device_id"])

    async def _wait_gone(self, name: str, timeout: float = 30):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st, _ = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/pods/{name}")
            if st == 404:
                return
            await asyncio.sleep(0.5)

    async def _wait_ready(self, name: str, timeout: float = 240) -> str:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            st, pod = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/pods/{name}")
            s = pod.get("status") or {}
            ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in s.get("conditions") or [])
            if st == 200 and ready and s.get("podIP"):
                return s["podIP"]
            if s.get("phase") in ("Succeeded", "Failed"):
                raise RuntimeError("the machine stopped while starting")
            await asyncio.sleep(0.7)
        raise RuntimeError("the machine did not become ready in time")

    async def delete(self, user_id: str):
        """The person deleted their cloud machine: pod, disk and secrets go."""
        name = machine_name(user_id)
        for path in (f"pods/{name}", f"persistentvolumeclaims/{name}-data", f"secrets/{name}"):
            await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/{path}")


class CapacityError(RuntimeError):
    pass
