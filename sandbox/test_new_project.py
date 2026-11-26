"""Start a project without GitHub -- test [NP] (sandbox/kxgit.py new_project, sandboxd /kxweb/project/new and
_local_repos). A temporary DATA_DIR; no network.

    python sandbox/test_new_project.py

  NP1 a project from a name: /data/workspace/my_projects/<safe name>, a README, its own git history (one commit on main)
  NP2 a name that's taken -> <name>-2; an empty or odd name -> a safe one; never outside my_projects
  NP3 it shows in the Code tab's resume list (_local_repos) as a project on this machine (local: true); clones don't
  NP4 at most MAX_PROJECTS -> 409 with plain words (open one, delete one, or connect GitHub)
  NP5 the route: /kxweb/project/new answers {ok, path} to the page
"""
import asyncio, json, os, shutil, subprocess, sys, tempfile
HERE = os.path.dirname(os.path.abspath(__file__))
tmp = tempfile.mkdtemp(prefix="kx-np-")
os.environ["DATA_DIR"] = tmp
sys.path.insert(0, HERE)
import kxgit

PASS = FAIL = 0
def check(name, cond, detail=""):
    global PASS, FAIL
    if cond: PASS += 1; print(f"PASS {name}")
    else: FAIL += 1; print(f"FAIL {name}  {str(detail)[:300]}")

try:
    kxgit._account = lambda: {"email": "dev@example.com", "name": "Dev"}
    st, out = kxgit.new_project("My Landing Page")
    p = out.get("path", "")
    log = subprocess.run(["git", "-C", p, "log", "--oneline"], capture_output=True, text=True).stdout.strip().splitlines() if p else []
    branch = subprocess.run(["git", "-C", p, "branch", "--show-current"], capture_output=True, text=True).stdout.strip() if p else ""
    check("NP1 my_projects/<safe name>, a README, its own history (one commit on main)",
          st == 200 and p.replace("\\", "/").endswith("/workspace/my_projects/My-Landing-Page") and os.path.isfile(os.path.join(p, "README.md"))
          and len(log) == 1 and branch == "main" and out.get("full_name") == "my_projects/My-Landing-Page", (st, out, log, branch))

    st2, out2 = kxgit.new_project("My Landing Page")
    st3, out3 = kxgit.new_project("")
    st4, out4 = kxgit.new_project("../../etc/passwd")
    inside = all(os.path.realpath(o.get("path", "")).startswith(os.path.realpath(kxgit.PROJECTS)) for o in (out2, out3, out4))
    check("NP2 taken -> -2; empty -> My-project; odd -> a safe name, never outside my_projects",
          out2.get("name") == "My-Landing-Page-2" and out3.get("name") == "My-project" and out4.get("name") == "etc-passwd" and inside,
          (out2, out3, out4))

    import importlib
    os.makedirs(os.path.join(tmp, "workspace", "octo", "repo", ".git"))
    sd_src = open(os.path.join(HERE, "sandboxd.py"), encoding="utf-8").read()
    start = sd_src.index("def _local_repos()")
    end = sd_src.index("\n\n\n", start)
    ns = {"os": os, "DATA_DIR": tmp}
    exec(sd_src[start:end], ns)
    repos = ns["_local_repos"]()
    local = {r["full_name"]: r.get("local", False) for r in repos}
    check("NP3 in the resume list: projects marked local, a clone not",
          local.get("my_projects/My-Landing-Page") is True and local.get("octo/repo") is False, local)

    for i in range(10):
        kxgit.new_project(f"extra {i}")
    st5, out5 = kxgit.new_project("one too many")
    check("NP4 past MAX_PROJECTS -> 409 with plain words", st5 == 409 and "GitHub" in out5.get("error", "")
          and len(kxgit.projects()) == kxgit.MAX_PROJECTS, (st5, out5, len(kxgit.projects())))

    check("NP5 the route is wired: /kxweb/project/new -> kxgit.new_project",
          '"/kxweb/project/new"' in sd_src and "kxgit.new_project" in sd_src)
finally:
    shutil.rmtree(tmp, ignore_errors=True)
print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
