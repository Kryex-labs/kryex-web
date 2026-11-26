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
import hashlib
import hmac
import os
import secrets as pysecrets
import ssl
import tempfile
import time

import json
import logging

import aiohttp
import google.auth
import google.auth.transport.requests

import store
from machines import Endpoint, machine_name, new_secrets

log = logging.getLogger("broker.gke")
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

    async def req_patch(self, path: str, body: dict) -> tuple[int, dict]:
        """A JSON merge patch (e.g. one annotation), leaving the rest of the object as it is."""
        if self.session is None:
            self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        headers = {"Authorization": f"Bearer {await self._token()}", "Content-Type": "application/merge-patch+json"}
        async with self.session.request("PATCH", f"{CLUSTER_ENDPOINT}{path}", data=json.dumps(body), headers=headers,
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


PUBLIC_ORIGIN = os.environ.get("PUBLIC_ORIGIN", "https://app.kryexlabs.com").rstrip("/")
TEMP_DATA = os.environ.get("MACHINE_TEMP_DATA", "4Gi")      # /data on the node's own disk when files live in storage
TEMP_EPHEMERAL = os.environ.get("MACHINE_TEMP_EPHEMERAL", "6Gi")   # /data + /tmp + working room, per machine
# What a machine gets, by what the person is doing. Chat needs little: a quarter of a CPU guaranteed, allowed to burst
# to a whole one when the node has it idle (Autopilot bursting), and 1.5 GiB (an idle machine uses ~110 MiB). Code gets
# the full machine. A running machine is never shrunk; it is grown to Code size only when no reply is running.
SIZES = {
    "chat": {"requests": {"cpu": os.environ.get("MACHINE_CHAT_CPU", "250m"), "memory": os.environ.get("MACHINE_CHAT_MEM", "1536Mi")},
             "limits": {"cpu": "1", "memory": os.environ.get("MACHINE_CHAT_MEM", "1536Mi")}},
    "code": {"requests": {"cpu": "1", "memory": "2Gi"}, "limits": {"cpu": "1", "memory": "2Gi"}},
}
_SIZE_RANK = {"chat": 0, "code": 1}


def size_of(pod: dict) -> str:
    """A running machine's size (machines from before sizes existed are Code size)."""
    s = (((pod or {}).get("metadata") or {}).get("annotations") or {}).get("kryex/size") or "code"
    return s if s in SIZES else "code"


# The machine's real secrets (SANDBOX_TOKEN, SANDBOX_DATA_KEY) are never in its pod spec: everything on the machine
# runs as one user and could read them from /proc/1/environ (security review 2026-11-19). The pod gets a ONE-TIME boot
# code instead; sandboxd trades it at /api/machine/boot for the secrets, before the backend, terminal or browser
# start, and holds them in memory only. The code is stored as a hash in its own Secret, expires after BOOT_TTL_S, and
# is used up by deleting that Secret with a resourceVersion precondition (one trade can win).
# Each start gets its OWN Secret, <name>-boot-<gen> (gen also in the pod's env as KX_BOOT_GEN): with one shared
# <name>-boot, two broker instances starting the same machine at once (a person reloading during the 2026-11-21 surge)
# each wrote a code, only one pod was created, and it held the code that had been overwritten -- "wrong, used or
# expired", 12 machines refused in an hour. <name>-boot stays readable for a pod started by an older broker.
# 30 minutes (was 10): a machine that waits for a new node in a surge must still find its code valid.
BOOT_TTL_S = int(os.environ.get("MACHINE_BOOT_TTL_S", "1800"))
BOOT_LABEL = "kryex/boot-of"


def _boot_name(name: str, gen: str = "") -> str:
    return f"{name}-boot-{gen}" if gen else f"{name}-boot"


class MachineStopped(RuntimeError):
    """The machine stopped while starting (its code refused, its files couldn't be restored, it crashed)."""


def _boot_hash(boot: str) -> str:
    return hashlib.sha256(b"kryex-machine-boot:" + boot.encode()).hexdigest()


def _pod_doc(name: str, app_version: str, image: str | None = None, annotations: dict | None = None,
             own_disk: bool = True, size: str = "code", boot: str = "", legacy: bool = False, boot_gen: str = "") -> dict:
    """own_disk=True: /data is the person's own disk (PVC), as before. False: /data is the node's fast temporary disk
    and the person's files live in Cloud Storage (sandbox/kxstore.py restores them on start, saves them as they
    change and once more when the machine stops -- hence the longer grace period)."""
    def from_secret(var, key):
        return {"name": var, "valueFrom": {"secretKeyRef": {"name": name, "key": key}}}
    storage_env = ([{"name": "KX_STORE_BUCKET", "value": store.BUCKET},
                    {"name": "KX_STORE_PREFIX", "value": store.prefix(name)},
                    {"name": "KX_STORE_TOKEN_URL", "value": f"{PUBLIC_ORIGIN}/api/machine/store-token"}]
                   if store.enabled() else [])
    # legacy: only for going back to an older image after a failed upgrade (it reads the secrets from its env).
    secret_env = ([from_secret("SANDBOX_TOKEN", "token"), from_secret("SANDBOX_DATA_KEY", "data_key")] if legacy else
                  [{"name": "SANDBOX_BOOT", "value": boot},
                   {"name": "KX_BOOT_URL", "value": f"{PUBLIC_ORIGIN}/api/machine/boot"},
                   *([{"name": "KX_BOOT_GEN", "value": boot_gen}] if boot_gen else [])])
    data_volume = ({"name": "data", "persistentVolumeClaim": {"claimName": f"{name}-data"}} if own_disk
                   else {"name": "data", "emptyDir": {"sizeLimit": TEMP_DATA}})
    ephemeral = "2Gi" if own_disk else TEMP_EPHEMERAL
    size = size if size in SIZES else "code"
    res = {"requests": {**SIZES[size]["requests"], "ephemeral-storage": ephemeral},
           "limits": {**SIZES[size]["limits"], "ephemeral-storage": ephemeral}}
    annotations = {**(annotations or {}), "kryex/size": size}
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name, "labels": {"app": "kryex-machine", "kxm": name}, "annotations": annotations or {}},
        "spec": {
            "runtimeClassName": "gvisor",                         # GKE Sandbox: a user-space kernel per pod
            "automountServiceAccountToken": False,               # no cluster credentials inside
            "enableServiceLinks": False,
            "restartPolicy": "Never",                            # an idle exit ends the pod (no billing)
            "terminationGracePeriodSeconds": 15 if own_disk else 60,   # temporary disk: room for the final save
            "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
                                "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "machine", "image": image or IMAGE, "imagePullPolicy": "IfNotPresent",
                "ports": [{"containerPort": 8080}],
                "env": [*secret_env, {"name": "KX_MACHINE", "value": name},
                        from_secret("SANDBOX_DEVICE_ID", "device_id"),
                        {"name": "KRYEX_APP_VERSION", "value": app_version},
                        {"name": "KRYEX_CLOUD_URL", "value": KRYEX_CLOUD_URL},
                        {"name": "IDLE_EXIT_S", "value": os.environ.get("IDLE_EXIT_S", "900")}, *storage_env],
                "resources": res,
                "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                    "capabilities": {"drop": ["ALL"]}},
                "readinessProbe": {"httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 1,
                                   "failureThreshold": 120},
                "volumeMounts": [{"name": "data", "mountPath": "/data"}, {"name": "tmp", "mountPath": "/tmp"}],
            }],
            "volumes": [data_volume, {"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}}],
        },
    }


class GKEProvider:
    def __init__(self):
        if not (IMAGE and CLUSTER_ENDPOINT and CLUSTER_CA_B64):
            raise SystemExit("SANDBOX_IMAGE, GKE_ENDPOINT and GKE_CA must be set for the GKE provider")
        self.k8s = K8s()
        self.locks: dict[str, asyncio.Lock] = {}
        self.tried: set[tuple[str, str]] = set()      # (machine, image) replacements already attempted here
        self.updated_at: dict[str, float] = {}        # machine -> when it was last replaced by a newer image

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

    async def _new_boot(self, name: str) -> tuple[str, str]:
        """(code, gen): a fresh one-time boot code in its own Secret <name>-boot-<gen> for the pod about to be created.
        Never touches another start's code; codes of earlier starts that have expired are cleaned up here."""
        await self._drop_expired_boots(name)
        boot, gen = pysecrets.token_urlsafe(32), pysecrets.token_hex(6)
        doc = _secret_doc(_boot_name(name, gen), {"hash": _boot_hash(boot), "exp": str(int(time.time()) + BOOT_TTL_S)})
        doc["metadata"]["labels"][BOOT_LABEL] = name
        st, j = await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/secrets", doc)
        if st not in (200, 201):
            raise RuntimeError(f"boot code create failed: {st} {j.get('message', '')[:200]}")
        return boot, gen

    async def _drop_boot(self, name: str, gen: str):
        await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/secrets/{_boot_name(name, gen)}")

    async def _drop_other_boots(self, name: str, keep: str):
        """Every code of this machine except `keep` (the pod that was just created): unused, so gone. Never raises."""
        try:
            st, j = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/secrets?labelSelector="
                                              f"{BOOT_LABEL.replace('/', '%2F')}%3D{name}")
            for it in (j.get("items") or []) if st == 200 else []:
                if it["metadata"]["name"] != _boot_name(name, keep):
                    await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/secrets/{it['metadata']['name']}")
            await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/secrets/{_boot_name(name)}")
        except Exception as e:
            log.warning("other boot codes of %s not dropped: %s", name, e)

    async def _drop_expired_boots(self, name: str):
        """Codes of earlier starts that can no longer be traded (expired): gone, so they don't pile up. Never raises."""
        try:
            now = time.time()
            st, j = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/secrets?labelSelector="
                                              f"{BOOT_LABEL.replace('/', '%2F')}%3D{name}")
            items = (j.get("items") or []) if st == 200 else []
            st, old = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/secrets/{_boot_name(name)}")
            if st == 200:
                items.append(old)                                     # the shared slot of an older broker
            for it in items:
                exp = int(base64.b64decode(((it.get("data") or {}).get("exp") or "MA==")).decode() or 0)
                if exp < now:
                    await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/secrets/{it['metadata']['name']}")
        except Exception as e:
            log.warning("old boot codes of %s not cleaned up: %s", name, e)

    async def boot_exchange(self, machine: str, boot: str, gen: str = "") -> dict | None:
        """The machine's one-time boot code -> its secrets, once: the code's Secret is deleted only if unchanged since
        it was read (two trades: one wins). A wrong, used or expired code -> None. gen: which start's code (a pod
        started by an older broker sends none and uses the shared <name>-boot)."""
        if not store.MACHINE_RE.fullmatch(machine or "") or not boot:
            return None
        if gen and not (len(gen) == 12 and all(c in "0123456789abcdef" for c in gen)):
            return None
        st, b = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/secrets/{_boot_name(machine, gen)}")
        if st != 200:
            return None
        d = {k: base64.b64decode(v).decode() for k, v in (b.get("data") or {}).items()}
        rv = (b.get("metadata") or {}).get("resourceVersion", "")
        if not d.get("hash") or not hmac.compare_digest(d["hash"], _boot_hash(boot)):
            return None
        gone = {"kind": "DeleteOptions", "apiVersion": "v1", "preconditions": {"resourceVersion": rv}}
        st, _ = await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/secrets/{_boot_name(machine, gen)}", gone)
        if st not in (200, 202):
            return None                                   # another trade won, or it was replaced meanwhile
        if time.time() > int(d.get("exp") or 0):
            return None                                   # expired: used up all the same
        st, j = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/secrets/{machine}")
        if st != 200:
            return None
        sec = {k: base64.b64decode(v).decode() for k, v in (j.get("data") or {}).items()}
        return {"token": sec.get("token", ""), "data_key": sec.get("data_key", "")} if sec.get("token") else None

    async def _ensure_pvc(self, name: str):
        st, _ = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/persistentvolumeclaims/{name}-data")
        if st == 404:
            st, j = await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/persistentvolumeclaims", _pvc_doc(name))
            if st not in (200, 201, 409):
                raise RuntimeError(f"disk create failed: {st} {j.get('message', '')[:200]}")

    async def _own_disk(self, name: str) -> bool:
        """Whether this machine runs on the person's own disk (PVC). With Cloud Storage on: only an older machine
        whose disk has not been copied to storage yet (kryex/migrated not set); new people never get a disk."""
        if not store.enabled():
            await self._ensure_pvc(name)
            return True
        st, pvc = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/persistentvolumeclaims/{name}-data")
        if st != 200:
            return False
        return not ((pvc.get("metadata") or {}).get("annotations") or {}).get("kryex/migrated")

    async def note_store(self, user_id: str, status: dict):
        """The machine reported its storage state (control status): once an older machine's own disk has been copied
        to Cloud Storage completely, mark the disk so the next start uses storage. The disk itself stays (nothing is
        deleted here); removing copied disks is a separate, later step."""
        st_store = (status or {}).get("store") or {}
        if not (store.enabled() and st_store.get("migrated")):
            return
        name = machine_name(user_id)
        st, pvc = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/persistentvolumeclaims/{name}-data")
        if st != 200 or ((pvc.get("metadata") or {}).get("annotations") or {}).get("kryex/migrated"):
            return
        patch = {"metadata": {"annotations": {"kryex/migrated": str(int(time.time()))}}}
        st, _ = await self.k8s.req_patch(f"/api/v1/namespaces/{NS}/persistentvolumeclaims/{name}-data", patch)
        log.info(json.dumps({"severity": "NOTICE", "message": f"machine {name}: disk copied to storage ({st})"}))

    async def storage_key_for(self, machine: str, sandbox_token: str) -> dict | None:
        """A machine asking for its storage key: only with its own SANDBOX_TOKEN (constant-time compare)."""
        import hmac
        if not store.enabled() or not store.MACHINE_RE.fullmatch(machine or "") or not sandbox_token:
            return None
        st, j = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/secrets/{machine}")
        if st != 200:
            return None
        want = base64.b64decode((j.get("data") or {}).get("token", "")).decode()
        if not want or not hmac.compare_digest(want, sandbox_token):
            return None
        return await store.storage_key(machine)

    async def _running_count(self) -> int:
        st, j = await self.k8s.req("GET", f"/api/v1/namespaces/{NS}/pods?labelSelector=app%3Dkryex-machine"
                                          "&fieldSelector=status.phase%3DRunning")
        return len(j.get("items") or []) if st == 200 else 0

    async def device_id(self, user_id: str) -> str:
        """The person's machine's device id (its secret), without starting the machine."""
        return (await self._secrets(machine_name(user_id)))["device_id"]

    async def ensure(self, user_id: str, app_version_for, may_upgrade=None, size: str = "chat",
                     may_resize=None) -> Endpoint:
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
            ann = (pod.get("metadata") or {}).get("annotations") or {} if st == 200 else {}
            if ann.get("kryex/updated-at"):
                self.updated_at[name] = float(ann["kryex/updated-at"])
            size = size if size in SIZES else "chat"
            have = size_of(pod) if st == 200 else size
            # Code needs the full machine: a running Chat-size machine is grown, but only when may_resize says nothing
            # would be cut off (no reply running); otherwise it keeps working at its size and the next visit retries.
            if (may_resize and phase == "Running" and ip0 and _SIZE_RANK[have] < _SIZE_RANK[size]
                    and not pod.get("metadata", {}).get("deletionTimestamp")):
                try:
                    grow = await may_resize(Endpoint(ws_url=f"ws://{ip0}:8080", token=secrets["token"],
                                                     device_id=secrets["device_id"]))
                except Exception:
                    grow = False
                if grow:
                    log.info(json.dumps({"severity": "NOTICE", "message": f"machine {name}: {have} -> {size} size"}))
                    ip = await self._replace(name, image or IMAGE, app_version_for(secrets["device_id"]), size=size)
                    return Endpoint(ws_url=f"ws://{ip}:8080", token=secrets["token"], device_id=secrets["device_id"],
                                    updated_at=self.updated_at.get(name, 0.0))
            # At most ONE attempt per machine and image version (here, and across broker instances: a failed attempt
            # leaves kryex/upgrade-failed on the pod it falls back to), so a new image that can't start never loops.
            if (may_upgrade and phase == "Running" and image and image != IMAGE and ip0
                    and ann.get("kryex/upgrade-failed") != IMAGE and (name, IMAGE) not in self.tried
                    and not pod.get("metadata", {}).get("deletionTimestamp")):
                try:
                    replace = await may_upgrade(Endpoint(ws_url=f"ws://{ip0}:8080", token=secrets["token"],
                                                         device_id=secrets["device_id"]))
                except Exception:
                    replace = False
                if replace:
                    self.tried.add((name, IMAGE))
                    ip = await self._replace(name, image, app_version_for(secrets["device_id"]),
                                             size=max(have, size, key=lambda x: _SIZE_RANK[x]))
                    return Endpoint(ws_url=f"ws://{ip}:8080", token=secrets["token"], device_id=secrets["device_id"],
                                    updated_at=self.updated_at.get(name, 0.0))
            if phase in ("Succeeded", "Failed") or (st == 200 and pod.get("metadata", {}).get("deletionTimestamp")):
                await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/pods/{name}?gracePeriodSeconds=0")
                await self._wait_gone(name)
                st = 404
            if st == 404:
                await self._create(name, app_version_for(secrets["device_id"]), size)
            try:
                ip = await self._wait_ready(name)
            except MachineStopped as e:
                # It stopped while starting (its code refused, its files not restored, a crash): start it afresh ONCE,
                # here, rather than showing the person an error and leaving the next visit to try again.
                log.warning(json.dumps({"severity": "WARNING", "kx_event": "machine_restarted_after_failed_start",
                                        "message": f"machine {name} stopped while starting ({e}); starting it afresh"}))
                await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/pods/{name}?gracePeriodSeconds=0")
                await self._wait_gone(name)
                await self._create(name, app_version_for(secrets["device_id"]), size)
                ip = await self._wait_ready(name)
        return Endpoint(ws_url=f"ws://{ip}:8080", token=secrets["token"], device_id=secrets["device_id"],
                        updated_at=self.updated_at.get(name, 0.0))

    async def _create(self, name: str, app_version: str, size: str):
        """Create the machine's pod with its own fresh boot code. If another broker instance created it first (409),
        that pod has its own code: ours is dropped, never written over theirs."""
        if await self._running_count() >= MAX_MACHINES:
            raise CapacityError("Kryex web is at capacity right now. Please try again in a few minutes.")
        own_disk = await self._own_disk(name)
        boot, gen = await self._new_boot(name)
        st, j = await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/pods",
                                   _pod_doc(name, app_version, own_disk=own_disk, size=size, boot=boot, boot_gen=gen))
        if st not in (200, 201):
            await self._drop_boot(name, gen)
            if st != 409:
                raise RuntimeError(f"machine create failed: {st} {j.get('message', '')[:200]}")
            return
        await self._drop_other_boots(name, gen)       # this pod is the machine now: no other start's code stays valid

    async def _replace(self, name: str, old_image: str, app_version: str, size: str = "code") -> str:
        """Replace a running machine with this release's image (its disk, /data, stays). If the new image doesn't
        start, go back to the old one, mark it so no broker tries this image on it again, and log it loudly."""
        now = time.time()
        log.info(json.dumps({"severity": "NOTICE", "message": f"machine {name}: replacing {old_image} with {IMAGE}"}))
        own_disk = await self._own_disk(name)
        grace = 5 if own_disk else 45                      # temporary disk: let the final save finish
        await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/pods/{name}?gracePeriodSeconds={grace}")
        await self._wait_gone(name, timeout=60 + grace)
        boot, gen = await self._new_boot(name)
        st, j = await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/pods", _pod_doc(
            name, app_version, annotations={"kryex/updated-at": str(now), "kryex/updated-from": old_image},
            own_disk=own_disk, size=size, boot=boot, boot_gen=gen))
        if st not in (200, 201):
            await self._drop_boot(name, gen)
        try:
            if st not in (200, 201, 409):
                raise RuntimeError(f"create failed: {st} {j.get('message', '')[:200]}")
            # Up to 7 minutes: a machine brings the person's files back from storage before it answers, and a big
            # workspace took 3+ minutes (2026-11-19: an upgrade gave up at 180 s, then restored all over again on
            # the old image). A machine that really fails still falls back at once (_wait_ready sees it stop).
            ip = await self._wait_ready(name, timeout=420)
            self.updated_at[name] = now
            return ip
        except Exception as e:
            log.error(json.dumps({"severity": "ERROR", "message": f"machine {name}: new image {IMAGE} failed to start "
                                  f"({e}); going back to {old_image}", "kx_event": "machine_upgrade_failed"}))
            await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/pods/{name}?gracePeriodSeconds=0")
            await self._wait_gone(name, timeout=60)
            # The older image may predate boot codes: it gets its secrets the old way (legacy), this once.
            # TODO(2026-11-19, security review): remove this legacy branch in the release right after the one that
            # introduced boot codes -- by then every image a machine can fall back to supports them.
            log.error(json.dumps({"severity": "ERROR", "message": f"machine {name}: falling back to {old_image} WITH "
                                  "its secrets in the pod env (legacy: that image may predate boot codes)",
                                  "kx_event": "machine_legacy_secrets"}))
            await self.k8s.req("POST", f"/api/v1/namespaces/{NS}/pods", _pod_doc(
                name, app_version, image=old_image, annotations={"kryex/upgrade-failed": IMAGE}, legacy=True))
            return await self._wait_ready(name)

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
                raise MachineStopped("the machine stopped while starting")
            await asyncio.sleep(0.7)
        raise RuntimeError("the machine did not become ready in time")

    async def delete(self, user_id: str):
        """The person deleted their cloud machine: pod, disk and secrets go."""
        name = machine_name(user_id)
        for path in (f"pods/{name}", f"persistentvolumeclaims/{name}-data", f"secrets/{name}", f"secrets/{name}-boot"):
            await self.k8s.req("DELETE", f"/api/v1/namespaces/{NS}/{path}")
        await store.delete_folder(name)                # and their files in Cloud Storage, old versions included


class CapacityError(RuntimeError):
    pass
