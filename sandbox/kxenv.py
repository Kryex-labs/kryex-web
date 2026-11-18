"""The environment for programs sandboxd starts itself (git for clone/fetch, the cloud browser).

sandboxd's own environment holds SANDBOX_TOKEN (what the broker presents) and SANDBOX_DATA_KEY (decrypts the stored
sign-in). A child started with {**os.environ} carried both -- and git reads /data/home/.gitconfig, which the agent and
the terminal can write: a planted credential helper, fsmonitor or hook would have received them. So every child gets an
allow-list, never sandboxd's environment (the same rule as Backend.env, sandboxd.py).
"""
import os

# Plain settings only: nothing here is a secret. Never SANDBOX_*.
_PASS = ("PATH", "LANG", "LC_ALL", "TZ", "DATA_DIR", "KRYEX_CLOUD_URL", "KRYEX_APP_VERSION")


def child_env(home: str, **extra: str) -> dict:
    env = {k: os.environ[k] for k in _PASS if os.environ.get(k)}
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    env["HOME"] = home
    env.update({k: v for k, v in extra.items() if v is not None})
    assert not any(k.startswith("SANDBOX_") for k in env), "a SANDBOX_ secret must never reach a child process"
    return env
