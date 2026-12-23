#!/usr/bin/env python3
"""image_patch.py's failure drills, on a real Docker, with throwaway containers and data. Run it as root on a
Docker host after a change to what image_patch.py does when something fails: the unit tests (test_image_patch.py) prove
the logic on a fake Docker, and this proves Docker behaves so.

    sudo python3 tests/drill.py [drill ...]

It brings up a registry on 127.0.0.1:5099 to play the publisher, and one small app per drill, each in a folder of its own
under a new temporary directory, and takes all of it away again. image_patch's state, log, lock and backups are the drill's own: the
night's aren't read or written. Nothing here touches a real container.

  cut        a run killed (SIGKILL) after it recreated the container: the next one goes back first, then updates
  stopped    a run killed, compose with it, while the old container is stopped and the new one not in its place yet
  group      two images updated together, one of them broken: both go back
  database   a release changes the database, then fails: left alone, the backup is the old data, docker-autoheal keeps off,
             and the README's steps (Going back after a failed database update) bring the old version and data back
  cutdb      a run killed after a release had started on the database: the next one goes on instead of back
  move       another tag put in the list by hand (v3 to v4), and the new one fails: backed up before it, left alone, and
             the README's steps bring the old tag and the old data back; then the same with a good one
  skip       one unhealthy container of two on an image: the other is updated, and it catches up once well
  game       a stopped game moves to the new image, stays stopped, and the played image is kept
Exit 0 only when every drill passed. Standard library only.
"""
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import image_patch as ip  # noqa: E402

REG = "127.0.0.1:5099"
ip.patched_ref = lambda upstream: "patched/" + upstream.removeprefix(REG + "/")      # no port inside a name
REG_NAME, REG_IMAGE = "ip-drill-registry", "public.ecr.aws/docker/library/registry:2"
BASE = "python:3.12-alpine"
APP = """
import http.server, json, os, sqlite3, sys, time
v = json.load(open("/version.json"))
db = os.environ.get("DB")
if db:
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE IF NOT EXISTS t (schema INTEGER, note TEXT)")
    if not c.execute("SELECT count(*) FROM t").fetchone()[0]:
        c.execute("INSERT INTO t VALUES (?, 'made by a person')", (v["n"],))
    c.commit()
    if c.execute("SELECT schema FROM t").fetchone()[0] > v["n"]:
        sys.exit("this database is from a newer version")
    c.execute("UPDATE t SET schema = ?" + (", note = 'mangled'" if v.get("mangle") else ""), (v["n"],))
    c.commit()
    time.sleep(v.get("slow", 0))
if v.get("crash"):
    sys.exit(3)
class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        sick = v.get("sick") or os.path.exists("/data/sick")
        self.send_response(503 if sick else 200); self.end_headers(); self.wfile.write(b"v%d" % v["n"])
    def log_message(self, *a): pass
http.server.HTTPServer(("", 8000), H).serve_forever()
"""
COMPOSE = """name: {name}
services:
{services}"""
SERVICE = """  {svc}:
    image: {ref}
    pull_policy: never
    container_name: {name}
    restart: "no"
    environment: {{DB: "{db}"}}
    volumes: ["{data}:/data"]
    healthcheck: {{test: ["CMD", "wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8000/"], interval: 2s, timeout: 2s, retries: 2}}
"""


class Failed(Exception):
    pass


def sh(*cmd, cwd=None, ok=True):
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=cwd)
    if ok and p.returncode:
        raise Failed(f"{' '.join(cmd)[:120]}: {(p.stderr or p.stdout).strip()[-300:]}")
    return p.stdout.strip()


def expect(what, got, want):
    if got != want:
        raise Failed(f"{what}: {got!r}, not {want!r}")
    print(f"    ✓ {what}: {got!r}", flush=True)


class Drill:
    """One drill's folder, images and containers."""

    def __init__(self, name, root):
        self.name, self.dir = name, os.path.join(root, name)
        os.makedirs(self.dir)
        self.state_file = os.path.join(self.dir, "state.json")
        self.entries, self.names = {}, []

    def up(self, part="app"):
        return f"{REG}/drill/{self.name}-{part}:latest"

    def publish(self, n, part="app", **behaviour):
        d = os.path.join(self.dir, f"build-{part}-{n}")
        os.makedirs(d)
        for f, text in (("app.py", APP), ("version.json", json.dumps(dict(behaviour, n=n))),
                        ("Dockerfile", f'FROM {BASE}\nCOPY app.py version.json /\nCMD ["python3", "-u", "/app.py"]\n')):
            with open(os.path.join(d, f), "w", encoding="utf-8") as h:
                h.write(text)
        src = f"{REG}/drill/{self.name}-{part}:src"
        sh("docker", "build", "-q", "-t", src, d)
        sh("docker", "tag", src, self.up(part))
        sh("docker", "push", "-q", self.up(part))
        sh("docker", "rmi", src, self.up(part))
        return self

    def deploy(self, parts, **entry):
        """parts: {part: [containers]}. On the publisher's image, built by name, then switched, as the rollout does."""
        services, refs = "", []
        for part, names in parts.items():
            self.entries[self.up(part)] = dict(entry, containers=[f"ip-drill-{n}" for n in names], layer=False)
            refs.append(self.up(part))
            sh("docker", "pull", "-q", self.up(part))
            for n in names:
                data = os.path.join(self.dir, "data-" + n)
                os.makedirs(data)
                self.names.append(f"ip-drill-{n}")
                services += SERVICE.format(svc=n, ref=ip.patched_ref(self.up(part)), name=f"ip-drill-{n}", data=data,
                                           db="/data/app.db" if entry.get("database") else "")
        switched = COMPOSE.format(name=f"ip-drill-{self.name}", services=services)
        before = switched
        for ref in refs:
            before = before.replace(ip.patched_ref(ref), ref)
        for text in (before, switched):
            with open(os.path.join(self.dir, "compose.yaml"), "w", encoding="utf-8") as h:
                h.write(text)
            if text is switched:
                expect("built by name", self.run("build"), 0)
            self.compose("up", "-d")
        for n in self.names:
            self.until_healthy(n)
        return self

    def compose(self, *a):
        sh("docker", "compose", "-f", os.path.join(self.dir, "compose.yaml"), *a, cwd=self.dir)

    def until_healthy(self, n):
        for _ in range(40):
            if ip.health(ip.inspect(n) or {})[0]:
                return
            time.sleep(1)
        c = ip.inspect(n) or {}
        said = subprocess.run(["docker", "logs", "--tail", "3", n], capture_output=True, text=True)
        raise Failed(f"{n} never got healthy: {ip.health(c)[2] if c else 'not there'}; it said: "
                     f"{(said.stdout + said.stderr).strip()[-300:]!r}")

    def run(self, mode="run"):
        """One night, in a process of its own: what a real run is, and what can be killed."""
        return self.start(mode).wait()

    def start(self, mode="run"):
        job = {"entries": self.entries, "state": self.state_file, "mode": mode, "dir": self.dir}
        return subprocess.Popen([sys.executable, os.path.abspath(__file__), "--night", json.dumps(job)],
                                start_new_session=True)

    def state(self, part="app"):
        with open(self.state_file, encoding="utf-8") as h:
            return json.load(h)[ip.patched_ref(self.up(part))]

    def version(self, n):
        out = sh("docker", "inspect", "-f", "{{.Image}}", n)
        return json.loads(sh("docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", out, "/version.json"))["n"]

    def note(self, n="app"):
        db = sqlite3.connect(os.path.join(self.dir, "data-" + n, "app.db"))
        try:
            return db.execute("SELECT schema, note FROM t").fetchone()
        finally:
            db.close()

    def clean(self):
        for n in self.names:
            sh("docker", "rm", "-f", n, ok=False)
        for n in sh("docker", "ps", "-a", "--format", "{{.Names}}").split():
            if any(n.endswith("_" + x) for x in self.names):        # compose's name for one it was making
                sh("docker", "rm", "-f", n, ok=False)
        ip.free_autoheal(self.names)
        sh("docker", "network", "rm", f"ip-drill-{self.name}_default", ok=False)
        for ref in sh("docker", "images", "--format", "{{.Repository}}:{{.Tag}}").splitlines():
            if f"drill/{self.name}-" in ref:
                sh("docker", "rmi", "-f", ref, ok=False)


def night(job):
    """A night of image_patch's own code on the drill's entries, with everything it writes in the drill's folder and
    its waits shortened. The registry here speaks http, so the question whether the network is up asks that."""
    ip.STATE, ip.LOG = job["state"], os.path.join(job["dir"], "log")
    ip.BACKUPS = os.path.join(job["dir"], "backups")
    ip.PLAYED, ip.AUTOHEAL = 5, "/nonexistent"      # so the database drills run before docker-autoheal is updated too
    ip.CHECK_WAIT, ip.CHECK_TRIES, ip.STABLE, ip.BUILD_RETRY_WAIT = 2, 15, 5, 1
    ip.network_ok = lambda upstream: ip.probe({"url": f"http://{REG}/v2/"}) is None
    state = ip.load(ip.STATE, {})
    members = [ip.Job(up, e, state) for up, e in job["entries"].items()]
    code = ip.patch_group(members, job["mode"], time.strftime("%F"), persist=lambda: ip.save(ip.STATE, state))
    ip.save(ip.STATE, state)
    return code


def replaced(name):
    """Whether the container has another image than now. One quick question: on a busy host, asking the image for its
    version took so long that the run had finished before it could be cut off."""
    was = ip.inspect(name)["Image"]
    return lambda: (ip.inspect(name) or {}).get("Image", was) != was


def kill_once(d, when):
    """Start a night and kill it outright, as a power cut would, as soon as when() is true."""
    p = d.start()
    for _ in range(300):
        if when():
            break
        time.sleep(0.1)
    else:
        os.killpg(p.pid, signal.SIGKILL)
        raise Failed("the moment to kill the run never came")
    os.killpg(p.pid, signal.SIGKILL)                # compose with it, as systemd does
    p.wait()
    print("    (killed the run)", flush=True)


def drill_cut(d):
    d.publish(1).deploy({"app": ["cut"]})
    d.publish(2)
    kill_once(d, replaced("ip-drill-cut"))
    expect("the state on disk says a change was going on", "pending" in d.state(), True)
    good = d.state()["good"]["digest"] if "good" in d.state() else d.state()["current"]["digest"]
    expect("the next night", d.run(), 0)
    log = open(os.path.join(d.dir, "log"), encoding="utf-8").read()
    expect("it went back first", "back and ok on the image before the cut-off run" in log, True)
    expect("and then updated", d.version("ip-drill-cut"), 2)
    expect("the image kept to go back to is the checked one",
           sh("docker", "image", "inspect", "-f", '{{index .Config.Labels "io.image-patch.digest"}}',
              ip.tagged(ip.patched_ref(d.up()), "previous")), good)
    # the same with a release that is no good: the half-done one must not become the one to go back to
    d.publish(3, sick=True)
    kill_once(d, replaced("ip-drill-cut"))
    expect("the night after a cut-off bad release", d.run(), 1)
    expect("back on", d.version("ip-drill-cut"), 2)
    expect("the bad release is blocked", len(d.state()["failed_releases"]), 1)
    expect("and a third night changes nothing", (d.run(), d.version("ip-drill-cut")), (0, 2))


def drill_stopped(d):
    """Killed while compose has stopped the old container and not yet put the new one in its place."""
    d.publish(1).deploy({"app": ["stopped"]})
    d.publish(2)
    kill_once(d, lambda: "_ip-drill-stopped" in sh("docker", "ps", "-a", "--format", "{{.Names}}"))
    for _ in range(30):                             # dockerd finishes the stop by itself
        if not ip.inspect("ip-drill-stopped")["State"]["Running"]:
            break
        time.sleep(1)
    left = ip.inspect("ip-drill-stopped")
    expect("the old one is stopped, under its own name", (left["State"]["Running"], d.version("ip-drill-stopped")), (False, 1))
    expect("the next night", d.run(), 0)
    expect("updated, and running", (d.version("ip-drill-stopped"), ip.inspect("ip-drill-stopped")["State"]["Running"]), (2, True))
    expect("with nothing left beside it", [n for n in sh("docker", "ps", "-a", "--format", "{{.Names}}").split() if "drill-stopped" in n],
           ["ip-drill-stopped"])


def drill_group(d):
    d.publish(1).publish(1, "ml").deploy({"app": ["server"], "ml": ["ml"]}, group="drill")
    d.publish(2).publish(2, "ml", crash=True)
    expect("the night one of the two is broken", d.run(), 1)
    expect("both went back", (d.version("ip-drill-server"), d.version("ip-drill-ml")), (1, 1))
    d.publish(3).publish(3, "ml")
    expect("the next release of both", d.run(), 0)
    expect("both moved", (d.version("ip-drill-server"), d.version("ip-drill-ml")), (3, 3))


def drill_database(d):
    data = os.path.join(d.dir, "data-app", "app.db")
    d.publish(1).deploy({"app": ["app"]}, database={"sqlite": [data]}, wait=30)
    expect("the data", d.note(), (1, "made by a person"))
    d.publish(2, mangle=True, sick=True)
    since = str(int(time.time()))
    expect("the night of the failed database update", d.run(), 7)
    expect("left on the release that failed", d.version("ip-drill-app"), 2)
    expect("whose change to the data stands", d.note(), (2, "mangled"))
    if os.path.exists("/usr/local/sbin/docker-autoheal") and ip.HOLD in open("/usr/local/sbin/docker-autoheal").read():
        log = sh("journalctl", "-t", "docker-autoheal", "--since", "@" + since, "--no-pager", ok=False)
        restarts = log.count("ip-drill-app: unhealthy: restarting")
        expect("docker-autoheal kept off it", restarts, 0)
    else:
        print("    (docker-autoheal here doesn't know the hold yet: not checked)", flush=True)
    held = d.state()["held"]
    ref = ip.patched_ref(d.up())
    expect("a night later it is still left alone", (d.run(), d.version("ip-drill-app")), (7, 2))
    # README, Going back after a failed database update, step by step
    d.compose("stop")
    for f in (data, data + "-wal", data + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    shutil.copy2(os.path.join(held["backup"], "app.db"), data)
    sh("docker", "tag", ip.tagged(ref, "previous"), ref)
    d.compose("up", "-d")
    d.until_healthy("ip-drill-app")
    expect("back on the old version", d.version("ip-drill-app"), 1)
    expect("with the old data", d.note(), (1, "made by a person"))
    expect("the next night takes that as said", (d.run(), d.version("ip-drill-app")), (0, 1))
    expect("and won't try that release again", len(d.state()["failed_releases"]), 1)
    d.publish(3, slow=4)
    expect("but takes the next one", (d.run(), d.version("ip-drill-app"), d.note()), (0, 3, (3, "made by a person")))


def drill_cutdb(d):
    data = os.path.join(d.dir, "data-cutdb", "app.db")
    d.publish(1).deploy({"app": ["cutdb"]}, database={"sqlite": [data]}, wait=20)
    d.publish(2, slow=5)
    kill_once(d, replaced("ip-drill-cutdb"))
    expect("the next night goes on", d.run(), 0)
    expect("on the new release", (d.version("ip-drill-cutdb"), d.note("cutdb")), (2, (2, "made by a person")))
    expect("nothing left open", "pending" in d.state(), False)


def drill_move(d):
    data = os.path.join(d.dir, "data-move", "app.db")
    d.publish(1).deploy({"app": ["move"]}, database={"sqlite": [data]}, wait=20)
    old, new, file = ip.patched_ref(d.up()), ip.patched_ref(d.up("new")), os.path.join(d.dir, "compose.yaml")
    entry = d.entries[d.up()]

    def compose_names(a, b):
        with open(file, encoding="utf-8") as h:
            text = h.read()
        with open(file, "w", encoding="utf-8") as h:
            h.write(text.replace(a, b))
        d.compose("up", "-d")

    def move(n, **behaviour):
        d.publish(n, part="new", **behaviour)
        d.entries = {d.up("new"): entry}
        expect("built by name, on the list's new tag", d.run("build"), 0)
        compose_names(old, new)
    move(2, mangle=True, sick=True)
    time.sleep(3)
    expect("the new tag has changed the data", d.note("move"), (2, "mangled"))
    expect("the night finds it failing and leaves it", (d.run(), d.version("ip-drill-move")), (7, 2))
    backup = d.state("new")["moved"]["backup"]
    d.compose("stop")
    for f in (data, data + "-wal", data + "-shm"):
        if os.path.exists(f):
            os.remove(f)
    shutil.copy2(os.path.join(backup, "app.db"), data)
    d.entries = {d.up(): entry}
    compose_names(new, old)
    d.until_healthy("ip-drill-move")
    expect("back on the old tag with the old data", (d.version("ip-drill-move"), d.note("move")), (1, (1, "made by a person")))
    expect("and the night is content", d.run(), 0)
    move(3)
    d.until_healthy("ip-drill-move")
    expect("a good one settles", (d.run(), "moved" in d.state("new"), d.note("move")), (0, False, (3, "made by a person")))


def drill_skip(d):
    d.publish(1).deploy({"app": ["well", "sick"]})
    flag = os.path.join(d.dir, "data-sick", "sick")
    open(flag, "w").close()
    for _ in range(30):
        if (ip.inspect("ip-drill-sick")["State"].get("Health") or {}).get("Status") == "unhealthy":
            break
        time.sleep(1)
    d.publish(2)
    # docker-autoheal restarts it meanwhile, which changes neither its image nor its health
    code = d.run()
    expect("the night with one unhealthy", (code, d.version("ip-drill-well"), d.version("ip-drill-sick")), (3, 2, 1))
    ip.hold_autoheal(["ip-drill-sick"])         # one restart of its, late, would make it "starting" just as it is looked at
    os.remove(flag)
    time.sleep(12)
    d.until_healthy("ip-drill-sick")
    expect("the night it is well", (d.run(), d.version("ip-drill-sick")), (0, 2))
    expect("nothing kept for it any more", ip.image_id(ip.kept(ip.patched_ref(d.up()), "ip-drill-sick")), None)


def drill_game(d):
    d.publish(1).deploy({"app": ["game"]}, game=True)
    d.publish(2)
    expect("while it runs", (d.run(), d.version("ip-drill-game")), (0, 1))
    d.compose("stop")
    expect("once stopped", (d.run(), d.version("ip-drill-game")), (0, 2))
    expect("still stopped", ip.inspect("ip-drill-game")["State"]["Status"], "created")
    played = ip.tagged(ip.patched_ref(d.up()), "played")
    first = ip.image_id(played)
    d.publish(3)
    expect("a release nobody played", (d.run(), d.version("ip-drill-game")), (0, 3))
    expect("the played image is still the one kept", ip.image_id(played), first)


DRILLS = {k[6:]: v for k, v in list(globals().items()) if k.startswith("drill_")}


def registry(up):
    sh("docker", "rm", "-f", "-v", REG_NAME, ok=False)
    if up:
        sh("docker", "run", "-d", "--name", REG_NAME, "-p", f"{REG}:5000", REG_IMAGE)
        for _ in range(30):
            if ip.probe({"url": f"http://{REG}/v2/"}) is None:
                return
            time.sleep(1)
        raise Failed("the drill's registry doesn't answer")


def main(argv):
    if argv[:1] == ["--night"]:
        return night(json.loads(argv[1]))
    names = [a for a in argv if not a.startswith("-")] or list(DRILLS)
    unknown = [n for n in names if n not in DRILLS]
    if unknown:
        print(f"no such drill: {', '.join(unknown)}")
        return 2
    os.umask(0o077)                         # a copy of real data can lie in here: root's alone, as mkdtemp makes it
    root = tempfile.mkdtemp(prefix="image-patch-drill.")
    bad, lock = [], threading.Lock()

    def go(n):
        d = Drill(n, root)
        try:
            DRILLS[n](d)
            print(f"✓ {n}: passed", flush=True)
        except Exception as e:
            with lock:
                bad.append(n)
            print(f"✗ {n}: FAILED: {type(e).__name__}: {e}", flush=True)
        finally:
            d.clean()
    try:
        registry(True)
        threads = [threading.Thread(target=go, args=(n,)) for n in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        registry(False)
        shutil.rmtree(root, ignore_errors=True)
    print(f"RESULT={'FAILED: ' + ', '.join(bad) if bad else 'ok'} ({len(names)} drills)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
