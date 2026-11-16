"""Uploads never go through a planted symlink -- test [LK]. Runs INSIDE a sandbox container, as the machine's user:

    docker exec -i <container> python - < sandbox/test_kxfiles_links.py

Code running on the machine (the agent, install scripts) can write under /data and plant links. Each case uses its
own throwaway DATA_DIR under /tmp and checks nothing is written or deleted outside it.
  LK1 a symlinked uploads root           -> refused, nothing written where it points
  LK2 a symlinked date folder            -> refused, nothing written where it points
  LK3 a symlink at the file's name       -> the upload takes another name; the link's target untouched
  LK4 the .part file swapped for a link mid-upload -> refused, the target untouched
  LK5 cleanup (oldest first) never deletes through a link, and never deletes a link's target
  LK6 files are created 0644 (never executable)
"""
import base64
import datetime
import importlib
import os
import shutil
import stat
import sys
import tempfile

sys.path.insert(0, "/app")
ok = True


def check(cond, label, detail=""):
    global ok
    ok &= bool(cond)
    print(("PASS " if cond else "FAIL ") + label + ("" if cond else f"  {detail}"))


def fresh():
    base = tempfile.mkdtemp(prefix="lk-", dir="/tmp")
    data, outside = os.path.join(base, "data"), os.path.join(base, "outside")
    os.mkdir(data); os.mkdir(outside)
    os.environ["DATA_DIR"] = data
    import kxfiles
    importlib.reload(kxfiles)
    return kxfiles, data, outside, base


def up(kx, name, content):
    s, b = kx.begin({"name": name, "size": len(content)})
    if s != 200:
        return s, b
    s2, b2 = kx.chunk({"id": b["id"], "offset": 0, "b64": base64.b64encode(content).decode()})
    if s2 != 200:
        return s2, b2
    return kx.end({"id": b["id"]})


today = datetime.date.today().isoformat()

kx, data, outside, base = fresh()
os.symlink(outside, os.path.join(data, "uploads"))
s, b = up(kx, "a.txt", b"hello")
check(s == 409 and os.listdir(outside) == [], "LK1 symlinked uploads root refused, nothing written outside", (s, b, os.listdir(outside)))
shutil.rmtree(base)

kx, data, outside, base = fresh()
os.mkdir(os.path.join(data, "uploads"))
os.symlink(outside, os.path.join(data, "uploads", today))
s, b = up(kx, "a.txt", b"hello")
check(s == 409 and os.listdir(outside) == [], "LK2 symlinked date folder refused, nothing written outside", (s, b, os.listdir(outside)))
shutil.rmtree(base)

kx, data, outside, base = fresh()
os.makedirs(os.path.join(data, "uploads", today))
target = os.path.join(outside, "victim.txt")
open(target, "w").write("original")
os.symlink(target, os.path.join(data, "uploads", today, "a.txt"))
os.symlink(target, os.path.join(data, "uploads", today, "a (2).txt.part"))
s, b = up(kx, "a.txt", b"hello")
check(s == 200 and open(target).read() == "original" and not b["path"].endswith("/a.txt")
      and stat.S_ISREG(os.lstat(b["path"]).st_mode), "LK3 a link at the name: another name used, target untouched", (s, b, open(target).read()))
check(stat.S_IMODE(os.lstat(b["path"]).st_mode) & 0o111 == 0, "LK6 created without execute bits", oct(os.lstat(b["path"]).st_mode))
shutil.rmtree(base)

kx, data, outside, base = fresh()
target = os.path.join(outside, "victim.txt")
open(target, "w").write("original")
s, b = kx.begin({"name": "b.txt", "size": 10})
part = b["path"] + ".part"
os.unlink(part)
os.symlink(target, part)                               # swapped for a link mid-upload
s2, b2 = kx.chunk({"id": b["id"], "offset": 0, "b64": base64.b64encode(b"0123456789").decode()})
check(s2 == 409 and open(target).read() == "original", "LK4 .part swapped for a link mid-upload: refused, target untouched", (s2, b2, open(target).read()))
shutil.rmtree(base)

kx, data, outside, base = fresh()
kx.MAX_TOTAL = 30
day = os.path.join(data, "uploads", "2000-01-01")
os.makedirs(day)
keep = os.path.join(outside, "keep.txt")
open(keep, "w").write("x" * 25)
os.symlink(keep, os.path.join(day, "link-to-keep.txt"))
os.symlink(outside, os.path.join(data, "uploads", "1999-01-01"))
old = os.path.join(day, "old.txt")
open(old, "w").write("y" * 25)
os.utime(old, (1, 1))
s, b = up(kx, "new.txt", b"z" * 20)
check(s == 200 and os.path.exists(keep) and os.path.islink(os.path.join(day, "link-to-keep.txt"))
      and os.listdir(outside) == ["keep.txt"] and not os.path.exists(old),
      "LK5 cleanup removed the old plain file only; nothing deleted through or at a link", (s, b, os.listdir(outside), os.path.exists(old)))
shutil.rmtree(base)

print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
