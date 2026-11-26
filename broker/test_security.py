"""client_ip: a forged X-Forwarded-For can never choose the IP (rate limits, Kryex Cloud presence).

    python broker/test_security.py
"""
import os, sys
os.environ["TRUSTED_PROXY_HOPS"] = "1"
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import security as S


class H:
    def __init__(self, lines): self.lines = list(lines)
    def getall(self, k, d=None): return self.lines or (d if d is not None else [])


class R:
    def __init__(self, *lines): self.headers, self.transport = H(lines), None


LB = "34.107.225.42"
CASES = {
    "Cloud Run directly":               (R("203.0.113.9"), "203.0.113.9"),
    "directly, forged":                 (R("1.2.3.4, 203.0.113.9"), "203.0.113.9"),
    "through the load balancer":        (R(f"203.0.113.9, {LB}"), "203.0.113.9"),
    "load balancer, forged":            (R(f"1.2.3.4, 203.0.113.9, {LB}"), "203.0.113.9"),
    "forged load-balancer entry":       (R(f"1.2.3.4, {LB}, 203.0.113.9, {LB}"), "203.0.113.9"),
    "load balancer + Google front end": (R(f"203.0.113.9, {LB}, 35.191.1.2"), "203.0.113.9"),
    "two header lines":                 (R("1.2.3.4", f"203.0.113.9, {LB}"), "203.0.113.9"),
    "garbage where proxies write":      (R("203.0.113.9, nonsense"), "unknown"),
    "no header":                        (R(), "unknown"),
    "IPv6 client":                      (R(f"2001:db8::7, {LB}"), "2001:db8::7"),
}
bad = 0
for name, (req, want) in CASES.items():
    got = S.client_ip(req)
    bad += got != want
    print(("PASS " if got == want else "FAIL ") + f"{name}: {got}")

# The page's Permissions-Policy: the mic for this site's own pages (Chat and Code dictation), nothing else opened up.
pp = {k.strip(): v for k, v in (x.split("=", 1) for x in S.security_headers(True)["Permissions-Policy"].split(","))}
ok = pp.get("microphone") == "(self)" and all(pp.get(k) == "()" for k in ("camera", "geolocation", "payment", "usb"))
bad += not ok
print(("PASS " if ok else "FAIL ") + f"Permissions-Policy: microphone for this site only, the rest still off: {pp}")
print("ALL PASS" if not bad else f"{bad} FAILED")
sys.exit(1 if bad else 0)
