#!/usr/bin/env python3
"""image_patch.py: keep a Docker host's containers up to date, with checks and a way back.

A nightly job for containers run with Docker Compose. It takes each publisher's new release, and between releases it can
add the security fixes the image's own distribution already has (publishers often take weeks to rebuild). After every
change it checks that the container really works, and puts the old image back when it doesn't. An app that changes its
database on a new release is backed up first, and never put back by itself.

Each night, for every upstream image listed for this host in image_patch.json:
  1. pull the upstream tag (this job is those containers' only updater: turn any other off for them);
  2. build patched/<upstream>: FROM the upstream digest, USER root, `apk upgrade` or `apt-get upgrade` (cache-busted by
     the day, so new distribution fixes come in without a new upstream build), the image's own USER put back, and the
     package list written to /usr/local/share/image-patch/packages;
  2a. an app's own Python packages aren't the distribution's, so the upgrade can't reach them. The list can name some
     ("python"), each with the version that has the fix: one that is older in the image is raised to exactly that
     version, from PyPI; one as new or newer, or that the image no longer has, is left alone;
  2b. if the upgrade changed nothing (the upstream image's own package list is the same), use the upstream image as it
     is instead: patched/<upstream> is then the publisher's own layers with this job's labels and nothing added, so the
     container runs their image, and the apt or apk layer comes back only on a night the distribution has a fix their
     build lacks. The compose file stays on patched/ and this job stays its updater;
  3. if neither the upstream digest nor the package list changed since the build that runs, drop the candidate:
     nothing restarts;
  4. otherwise check each container that runs it (running, not restarting, healthy where it has a healthcheck), tag the
     candidate as patched/<upstream> (the old image stays as patched/<upstream>-previous), recreate each with its own
     compose project (`up -d --no-deps --no-build --pull never <service>`, read from the container's compose labels),
     and check again for about 3 minutes (or through its own health check's start period, up to 15); on a failure
     the previous image goes back. A new release that failed is never tried again, and the one in use keeps getting its
     distribution's fixes; when only the packages had changed, that one build is never tried again. A failure while
     this machine can't reach the registry is held against neither;
  4b. a container that fails its checks before the change is skipped, not the others on its image: it keeps the image it
     runs (tagged ...-kept-<name>) and catches up on the first night it is well again;
  4c. the state is saved after each image, and before a tag moves it says so ("pending"): a run cut off halfway is put
     right by the next one, which goes back to the image before it and starts over.
Per image, the list can say more (image_patch.json, _entries): the publisher's image only, with no layer; images that
change together; Python packages of the app's own to raise; a database to back up before a new release, which then is
never put back by itself; a game, left stopped or left running; probes from outside the container; no spare copy of the
biggest images. An update that wouldn't leave 20 GB free isn't started.
A container still on the upstream image (compose not switched to patched/ yet) is left alone; its image is still built.
  5. with the setting "prune", tidy up (tidy()): images no tag names any more, and build cache over a week old or past
     10 GB, whoever made them.

  image_patch.py                 the nightly run (image-patch.timer; pick a time after the host's own reboots)
  image_patch.py --plan          what each listed image runs now and what was last built; changes nothing
  image_patch.py --check         each container's checks only; changes nothing
  image_patch.py --build-only IMAGE ...
                                 pull, build and tag patched/<IMAGE> without touching a container (switching a
                                 container to its patched image starts with this: the release in use). An image whose
                                 containers are already on it is refused: its tag would move under them, to a build
                                 nobody checked. When the list's tag was changed (v3 to v4), it is the new tag's newest
                                 release, and the app's database is backed up first; then at once compose up, and --check
  image_patch.py --seed          a new or rebuilt host, before its compose projects first start: every image on the list
                                 that has no patched/ copy here yet is pulled and gets one, the publisher's as it is.
                                 The first night makes it this job's own
  image_patch.py --rehearse NAME prove the rollback: NAME's image is replaced by a copy that exits at once, which must
                                 fail the checks and go back; nothing is pulled
  image_patch.py --backup IMAGE  back up the app's database as a new release would first; touches no container
  image_patch.py --coverage      the containers here that nothing updates; changes nothing
  image_patch.py --install       install as /usr/local/sbin/image-patch, its config, and its timer

Exit: 0 fine (patched, nothing new, or not switched yet); 1 rolled back, fine on the previous image; 2 still failing
after the rollback; 3 a container failed its checks before anything changed, or an image couldn't be built; 4 a listed
container isn't on its patched image yet; 5 busy (apt or another run); 6 an upstream pull failed (built from the image
already here); 7 an app failed on a new release that may have changed its database, and was left on it: the log names its
backup and its last good version; 8 a container nothing updates (once coverage is enforced). Anything but 0 leaves the unit failed, for
your own monitoring to notice. Log: /var/log/image-patch.log. Standard library only; needs Docker with the containerd
image store (the default for new installs since Docker 29) and the compose plugin. How to use it: README.md.
"""
import argparse
import datetime as dt
import glob
import gzip
import hashlib
import http.client
import json
import os
import pathlib
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
CONF = "/usr/local/lib/image-patch/image_patch.json"
PROGRAM, UNITS = "/usr/local/sbin/image-patch", "/etc/systemd/system"
STATE = "/var/lib/image-patch/state.json"
LOG = "/var/log/image-patch.log"
LOCK = "/run/image-patch.lock"
BACKUPS, KEEP_BACKUPS = "/var/lib/image-patch/backups", 3
AUTOHEAL = "/usr/local/sbin/docker-autoheal"
HOLD = "/var/lib/image-patch/hold"  # docker-autoheal leaves a container named by a file here alone, reboots included
PKGS = "/usr/local/share/image-patch/packages"
LABEL = "io.image-patch"
PLATFORM = "linux/" + {"aarch64": "arm64"}.get(os.uname().machine if hasattr(os, "uname") else "", "amd64")
CHECK_TRIES, CHECK_WAIT, STABLE = 18, 10, 30       # about 3 minutes; a container without a healthcheck: up 30 s
DB_WAIT = 1800                                       # an app changing its database on a new release
ROOM_LEFT, UNKNOWN_SIZE = 20e9, 10e9                 # disk that must stay free; an image never pulled here yet
PLAYED = 600                                         # a game server that ran this long was played on
MAX_WAIT = 900                                       # a health check's start period: waited out up to 15 min
ASK_WAITS = (2, 10, 30)                              # Docker restarting (its own updates do) isn't Docker gone
PULL_RETRIES = 2                                     # a run's retries of a failed pull, all images together
TIME_LIMIT, ENDS = 180, float("inf")                 # the unit's, in minutes; and when this run reaches it
BUILD_TIMEOUT, BUILD_RETRY_WAIT = 900, 60           # a normal build takes 10 s to 2 min (a big image's apt is the longest)
# apt gives up on a stalled mirror after 60 s and tries 3 times, instead of waiting with nothing to say: one night a
# build's apt printed nothing for 30 minutes, until the build timed out.
APT_NET = "-o Acquire::Retries=3 -o Acquire::http::Timeout=60"

# The package list, one "name=version" or apk "name-version" a line, sorted: written into each build, and read from the
# upstream image itself to see whether the upgrade changed anything.
PKG_LIST = {
    "apk": "apk info -v 2>/dev/null | sort",
    "apt": "dpkg-query -W -f='${Package}=${Version}\\n' | sort",
}
UPGRADE = {
    "apk": "apk upgrade --no-cache && mkdir -p {d} && " + PKG_LIST["apk"] + " > {f}",
    "apt": (f"export DEBIAN_FRONTEND=noninteractive && apt-get {APT_NET} update -qq && "
            f"apt-get -y -qq {APT_NET} -o Dpkg::Options::=--force-confold upgrade && rm -rf /var/lib/apt/lists/* && "
            "mkdir -p {d} && " + PKG_LIST["apt"].replace("{", "{{").replace("}", "}}") + " > {f}"),
}
# The app's own Python packages (2a), after the upgrade: run by the app's own interpreter, "raise" in the build and "list"
# on the upstream image, and both print the same list, for the package list. A package that isn't there is passed over;
# anything it can't read stops the build or the look, never passes for "nothing to do". pip reads none of the image's
# settings (another index, say), and takes wheels only: no package's build script runs as root here.
PYTHON_CODE = """
import importlib, os, re, subprocess, sys
from importlib import metadata

def have(name):
    importlib.invalidate_caches()
    try:
        return metadata.version(name) or sys.exit(name + ": its version can't be read")
    except metadata.PackageNotFoundError:
        return ""

def order(version):
    m = re.match("([0-9]+(?:[.][0-9]+)*)(.*)", version)
    if not m or "!" in version:
        sys.exit(version + ": not a version this can compare")
    numbers = [int(n) for n in m.group(1).split(".")]
    while numbers and not numbers[-1]:
        numbers.pop()
    return numbers, not re.match("[-_.]?(a|b|c|rc|pre|dev)", m.group(2), re.I)

for want in sys.argv[2:]:
    name, fixed = want.split("==")
    version = have(name)
    if sys.argv[1] == "raise" and version and order(version) < order(fixed):
        subprocess.run([sys.executable, "-I", "-m", "pip", "--isolated", "--disable-pip-version-check", "install",
                        "--no-cache-dir", "--no-deps", "--only-binary", ":all:", "--index-url", "https://pypi.org/simple",
                        want], check=True, stdout=2, env=dict(os.environ, PIP_CONFIG_FILE=os.devnull))
        version = have(name)
        if order(version) != order(fixed):
            sys.exit(name + " is " + version + " after raising it to " + fixed)
    print(name + "==" + version if version else name + " absent")
"""
# Where a container's compose project is, compose_of() reads from its labels, and a container has its image's labels too
# where compose sets none. An image could so name a file its own container wrote, for root to run. Blank here, they are
# compose's or nothing.
NO_PATHS = "".join(f' com.docker.compose.project.{k}=""' for k in ("working_dir", "config_files", "environment_file"))
DOCKERFILE = """FROM {base}
USER root
ARG PATCH_DAY
RUN {upgrade}
{python}{user}LABEL {label}="1" {label}.upstream="{upstream}" {label}.digest="{digest}"{no_paths}
"""
# The upstream image as it is, when its own packages are already the newest (2b): no RUN, so no layer and the same
# filesystem as the publisher's; only the labels, which tell a scanner what it really is, and .plain.
PLAIN = """FROM {base}
LABEL {label}="1" {label}.upstream="{upstream}" {label}.digest="{digest}" {label}.plain="1"{no_paths}
"""
REHEARSAL = 'FROM {image}\nENTRYPOINT ["/bin/sh", "-c", "exit 3"]\nCMD []\nHEALTHCHECK NONE\n'

TIMER, TIMEZONE = "05:30", ""                        # "": the host's own time zone
PRUNE = False                                        # images and build cache nobody uses, after each run
RUNBOOK = "README, Going back after a failed database update"
DOCS = "https://gitlab.com/sstangle73/image-patch"
ORDER = (7, 2, 3, 1, 8, 6, 4)                              # which exit wins when several happen


def run(cmd, timeout=900, cwd=None):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, cwd=cwd)
        return p.returncode, p.stdout, p.stderr
    except (subprocess.TimeoutExpired, OSError) as e:
        return 1, "", type(e).__name__


def log(msg):
    line = f"{time.strftime('%F %T')} {msg}"
    print(line, flush=True)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def patched_ref(upstream):
    return "patched/" + upstream


def tagged(ref, suffix):
    """patched/x/y:tag -> patched/x/y:tag-suffix"""
    repo, _, tag = ref.rpartition(":")
    return f"{repo}:{tag}-{suffix}" if repo and "/" not in tag else f"{ref}:latest-{suffix}"


class Stop(Exception):
    """Docker didn't answer, or didn't do what it was told: nothing more is changed for this image tonight. What was
    under way is in the state ("pending"), so the next run puts it right."""


def ask(cmd):
    """A docker inspect's output, or None when there is no such thing. Any other failure is asked again, for most of a
    minute, and then stops: "I couldn't look" must never read as "it isn't there"."""
    for wait in (*ASK_WAITS, None):
        rc, out, err = run(cmd, 60)
        if rc == 0 and out.strip():
            return out.strip()
        if re.search(r"no such (object|image|container)\b", err.lower()):         # not a missing socket's "no such file"
            return None
        if wait is None:
            raise Stop(f"{' '.join(cmd[:4])} {cmd[-1]}: {err.strip()[-200:] or 'no answer'}")
        time.sleep(wait)


def image_id(ref):
    return ask(["docker", "image", "inspect", "-f", "{{.Id}}", ref])


def tag(source, ref):
    """docker tag, and a look that it took: everything that goes back relies on where the tags point."""
    rc, _, err = run(["docker", "tag", source, ref], 60)
    if rc or image_id(ref) != image_id(source):
        raise Stop(f"{ref} couldn't be tagged: {err.strip()[-200:]}")


def inspect(name):
    out = ask(["docker", "inspect", name])
    return json.loads(out)[0] if out else None


def load(path, default=None):
    """A JSON file. A missing one is the default, if there is one; one that can't be read is an error, never empty: an
    empty list would update nothing and say all is well, an empty state forget what is held, blocked or half done."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        if default is None:
            raise
        return default


def use_settings(conf, host):
    """The config's "settings", over the defaults above. "hosts" in it: the same keys again, for one host only."""
    global LABEL, TIMER, TIMEZONE, RUNBOOK, DOCS, ROOM_LEFT, KEEP_BACKUPS, AUTOHEAL, PRUNE
    if not isinstance(conf, dict):
        raise ValueError("the list must be an object: {\"hosts\": ...}")
    s = dict(conf.get("settings") or {})
    s.update((s.pop("hosts", None) or {}).get(host) or {})
    unknown = set(s) - {"label", "timer", "timezone", "runbook", "docs", "keep_free_gb", "keep_backups", "autoheal", "prune"}
    if unknown:
        raise ValueError(f"unknown settings: {', '.join(sorted(unknown))}")
    LABEL, TIMER, TIMEZONE = s.get("label", LABEL), s.get("timer", TIMER), s.get("timezone", TIMEZONE)
    PRUNE = s.get("prune", PRUNE) is True
    RUNBOOK, DOCS, AUTOHEAL = s.get("runbook", RUNBOOK), s.get("docs", DOCS), s.get("autoheal", AUTOHEAL)
    free, KEEP_BACKUPS = s.get("keep_free_gb", ROOM_LEFT / 1e9), s.get("keep_backups", KEEP_BACKUPS)
    if type(free) not in (int, float) or not 0 <= free < 1e6:       # NaN fails this too
        raise ValueError("settings: keep_free_gb must be a number, 0 or more")
    ROOM_LEFT = free * 1e9
    if type(s.get("prune", False)) is not bool:
        raise ValueError("settings: prune must be true or false")
    if not all(isinstance(x, str) for x in (LABEL, TIMER, TIMEZONE, RUNBOOK, DOCS, AUTOHEAL)):
        raise ValueError("settings: label, timer, timezone, runbook, docs and autoheal must be text")
    if "\n" in DOCS or not re.fullmatch(r"[a-z0-9]+([.-][a-z0-9]+)*", LABEL) or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", TIMER) \
            or not re.fullmatch(r"[\w+/-]*", TIMEZONE):
        raise ValueError("settings: label, timer (HH:MM) or timezone isn't one")
    if type(KEEP_BACKUPS) is not int or KEEP_BACKUPS < 1:
        raise ValueError("settings: keep_backups must be 1 or more")


def save(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".state.", dir=os.path.dirname(path))
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1, sort_keys=True)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# -- containers -------------------------------------------------------------------------------------------------------
def health(c, restarts=True):
    """(ok, settled, why) for one container's inspect: ok and settled = passes; not settled = still starting.
    restarts=False ignores the restart count, for the look before a change: a crash weeks ago mustn't block patching."""
    st = c.get("State") or {}
    if st.get("Restarting") or not st.get("Running"):
        return False, True, f"not running ({st.get('Status', '?')}, exit {st.get('ExitCode', '?')})"
    if restarts and c.get("RestartCount"):
        return False, True, f"restarted {c['RestartCount']} times"
    h = (st.get("Health") or {}).get("Status")
    if h == "healthy":
        return True, True, "healthy"
    if h == "unhealthy":
        return False, True, "unhealthy"
    if h == "starting":
        return False, False, "health check starting"
    try:
        started = dt.datetime.fromisoformat(st.get("StartedAt", "")[:26].rstrip("Z") + "+00:00")
        up = (dt.datetime.now(dt.timezone.utc) - started).total_seconds()
    except ValueError:
        up = STABLE
    return (True, True, "running") if up >= STABLE else (False, False, f"up {int(up)} s")


PROBES = {}         # container -> its probes, from the host's list (main)
PROBE_TRIES = 3


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a):
        return None                                 # a sign-in redirect is an answer, not somewhere to follow


def when(text):
    """A Docker timestamp ("2026-12-23T05:30:18.123456789Z", or with an offset) as seconds, or None."""
    m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", text or "")
    return dt.datetime.fromisoformat(m[1] + (m[3] if m[3] != "Z" else "+00:00")).timestamp() if m else None


def probe(p, since=None):
    """One check from outside a container: None when it passes, else why not.
    {"url": ..., "expect": text in the body, "status": [codes]}, {"cmd": [...]} (exit 0), or {"container": another one
    that must be well (an app that uses this database)}: its own last check must be a pass, and from after this
    container started (since), or its "healthy" is about the database before the change."""
    if "container" in p:
        other = p["container"]
        c = inspect(other) or {}
        ok, _, why = health(c, restarts=False)
        h = (c.get("State") or {}).get("Health") or {}
        if ok and h.get("FailingStreak"):
            ok, why = False, "its last check failed"
        last = when((h.get("Log") or [{}])[-1].get("Start"))
        if ok and since and last and last < since:
            ok, why = False, "not checked since"
        if not ok:
            return f"{other}: {why}"
        return next((f"{other}: {bad}" for bad in (probe(q) for q in PROBES.get(other, []) if "container" not in q) if bad), None)
    if "cmd" in p:
        rc, out, err = run(p["cmd"], 60)
        return None if rc == 0 else f"{' '.join(p['cmd'])[:80]}: exit {rc} {(err or out).strip()[-120:]}"
    try:
        try:
            r = urllib.request.build_opener(NoRedirect).open(p["url"], timeout=10)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            code = r.status
            body = r.read(65536).decode("utf-8", "replace") if "expect" in p else ""
    except (OSError, ValueError, http.client.HTTPException) as e:      # a crashing app can answer anything, or half
        return f"{p['url']}: {getattr(e, 'reason', None) or type(e).__name__}"
    if not (code in p["status"] if "status" in p else 200 <= code < 400):
        return f"{p['url']}: HTTP {code}"
    return None if p.get("expect", "") in body else f"{p['url']}: no \"{p['expect']}\" in the answer"


def uptime(c):
    started = when((c.get("State") or {}).get("StartedAt"))
    return time.time() - started if started else STABLE


def look(name, c, restarts=True):
    """health(), and the container's probes from the list. With probes, a health check that takes longer to give its
    first verdict than the usual wait (some take 10 minutes) needn't be waited out: up a minute and answering will do."""
    if c is None:
        return False, False, "no such container"
    ok, settled, why = health(c, restarts)
    probes = PROBES.get(name)
    if not probes:
        return ok, settled, why
    slow = not settled and start_period(c) > CHECK_TRIES * CHECK_WAIT and uptime(c) >= 60
    if not ok and not slow:
        return ok, settled, why
    for p in probes:
        bad = probe(p, since=when((c.get("State") or {}).get("StartedAt")))
        if bad:
            return False, False, bad
    return True, True, f"{why}, and its probe answers"


def check_now(name, sleep=time.sleep):
    c = inspect(name)
    if c is None:
        return False, "no such container"
    for i in range(PROBE_TRIES):                    # a probe over the network can miss once; the container's state can't
        ok, _, why = look(name, c, restarts=False)
        if ok or not health(c, restarts=False)[0] or i == PROBE_TRIES - 1:
            return ok, why
        sleep(5)


def check_tries(c):
    """How many looks to wait for a recreated container: about 3 minutes, or longer for one whose own health check has
    a start period, which Docker reads as "starting" until it ends: that period and the checks after it, up to
    MAX_WAIT (an app can need 2 minutes and more to answer, with a check that gives it 90 s)."""
    hc = ((c or {}).get("Config") or {}).get("Healthcheck") or {}
    period = (hc.get("StartPeriod") or 0) / 1e9
    after = (hc.get("Interval") or 30e9) / 1e9 * ((hc.get("Retries") or 3) + 1)
    wait = min(MAX_WAIT, max(CHECK_TRIES * CHECK_WAIT, period + after if period else 0))
    return -(-int(wait) // CHECK_WAIT)


def start_period(c):
    return ((((c or {}).get("Config") or {}).get("Healthcheck") or {}).get("StartPeriod") or 0) / 1e9


def wait_ok(name, sleep=time.sleep, patient=0, was=0):
    """Look until it passes or the time is up. patient (seconds): an app changing its database on a new release may be
    unhealthy or restart on the way, so only the end counts; and it must then stay up, since restarts weren't counted.
    was: the restarts a container not made again had before tonight, which say nothing about tonight."""
    def inspect(n):
        c = globals()["inspect"](n)
        return c and dict(c, RestartCount=max(0, (c.get("RestartCount") or 0) - was))
    why, c = "never looked", None
    for _ in range(max(check_tries(inspect(name)), int(patient) // CHECK_WAIT)):
        c = inspect(name)
        ok, settled, why = look(name, c, restarts=not patient)
        if ok and patient:
            sleep(STABLE)
            again = inspect(name)
            if (again or {}).get("State", {}).get("StartedAt") != c["State"].get("StartedAt"):
                why = "restarted right after it passed"
                continue
            ok, _, why = look(name, again, restarts=False)
        if ok:
            return True, why
        if settled and not patient:
            # a crash, a restart or an unhealthy verdict: one more look, then stop
            sleep(CHECK_WAIT)
            c = inspect(name)
            ok, _, why2 = look(name, c)
            return (True, why2) if ok else (False, why)
        sleep(CHECK_WAIT)
    if c is not None and not patient and start_period(c) > MAX_WAIT and why == "health check starting":
        # a start period longer than the wait (one image's is an hour): its verdict would come after this run
        return True, f"running without a restart for {MAX_WAIT // 60} min; its health check allows itself longer"
    return False, why


def stopped_well(c):
    """Stopped by a person, or made and never started: not a start that failed, a crash or a kill for memory (143 and 137
    are what a stop itself leaves)."""
    s = (c or {}).get("State") or {}
    return s.get("Status") in ("created", "exited") and not s.get("Error") and not s.get("OOMKilled") \
        and s.get("ExitCode", 0) in (0, 130, 137, 143)


def start_again(name, only=None):
    """One that compose had stopped, or made and not started, when it failed or its run was cut off: nothing else starts
    it. only: in that state."""
    c = inspect(name)
    if c is None or (c.get("State") or {}).get("Running") or only and (c.get("State") or {}).get("Status") != only:
        return True, ""
    rc, _, err = run(["docker", "start", name], 300)
    return rc == 0, err.strip()[-300:]


def compose_of(c):
    """Where a container's compose project is, from its labels: [folder, files, project, service, env files]. The last is
    there only for a project started with --env-file (--env-file app.env): without it, compose would make the container
    again with every ${...} of its file empty (a database without its login, say)."""
    lab = (c.get("Config") or {}).get("Labels") or {}
    return [lab.get("com.docker.compose." + k) for k in ("project.working_dir", "project.config_files", "project", "service",
                                                         "project.environment_file")]


def compose_up(name, start=True, where=None):
    """Recreate one container through its own compose project, from its labels, or where it was if it is gone (a run
    killed between compose's removing the old one and making the new); start=False leaves it stopped."""
    c = inspect(name)
    wd, files, proj, svc, envs = (compose_of(c) if c else [*(where or [None] * 4), None])[:5]
    if not (wd and files and proj and svc):
        return False, "not a compose container" if c else "no such container"
    # Compose makes the new container as <12 hex>_<name> and renames it once the old one is gone. Killed in between, it
    # leaves that one behind, never started, and its next run trips over it (seen in the drill).
    out = run(["docker", "ps", "-a", "--filter", "status=created", "--format", "{{.Names}}"], 60)[1]
    for n in out.split():
        if re.fullmatch("[0-9a-f]{12}_" + re.escape(name), n):
            log(f"{n}: left by a cut-off compose, never started: removed")
            run(["docker", "rm", n], 60)
    cmd = ["docker", "compose", "-p", proj]
    for f in files.split(","):
        cmd += ["-f", f]
    for f in (envs or "").split(","):
        if f:
            cmd += ["--env-file", f]
    rc, out, err = run(cmd + ["up", "-d" if start else "--no-start", "--no-deps", "--no-build", "--pull", "never", svc],
                       600, cwd=wd)
    return rc == 0, (err or out).strip()[-300:]


# -- images -----------------------------------------------------------------------------------------------------------
def short_name(repo):
    """Docker records docker.io/apache/tika as apache/tika and docker.io/library/nginx as nginx."""
    return repo.removeprefix("docker.io/").removeprefix("library/")


def pull(upstream):
    """(repo@digest or None, pulled ok, why the pull failed)"""
    rc, _, err = run(["docker", "pull", "-q", upstream], 900)
    r2, out, _ = run(["docker", "image", "inspect", "-f", "{{range .RepoDigests}}{{println .}}{{end}}", upstream], 60)
    repo = upstream.rpartition(":")[0] if "/" not in upstream.rpartition(":")[2] else upstream
    digests = [d for d in out.split() if short_name(d.split("@")[0]) == short_name(repo)] if r2 == 0 else []
    return (digests[0] if digests else None), rc == 0, "" if rc == 0 else why_failed(err)


def pkg_manager(ref):
    rc, out, _ = run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "sh", ref, "-c",
                      "command -v apk || command -v apt-get || true"], 120)
    out = out.strip()
    return "apk" if out.endswith("/apk") else "apt" if out.endswith("/apt-get") else None


def config_user(ref):
    out = ask(["docker", "image", "inspect", "-f", "user={{.Config.User}}", ref])
    if out is None:
        raise Stop(f"{ref} is gone")                # never "no user": the build would leave it running as root
    user = out.removeprefix("user=").strip()
    if user and not re.fullmatch(r"[\w.-]+(:[\w.-]+)?", user):      # it goes into a Dockerfile: no lines of its own there
        raise Stop(f"{ref}: its user isn't a user: {user[:80]!r}")
    return user


def python_entry(upstream, e):
    """An entry's "python": {"interpreter": its path in the image, "packages": {name: version}}, or None. Each goes into
    a command that root runs, so only what a path, a name and a plain version are made of."""
    if e is None:
        return None
    if not (isinstance(e, dict) and set(e) == {"interpreter", "packages"} and isinstance(e["packages"], dict) and e["packages"]
            and re.fullmatch(r"(/[\w.-]+)+", str(e["interpreter"]))
            and all(re.fullmatch(r"[A-Za-z0-9]([\w.-]*[A-Za-z0-9])?", str(n)) and re.fullmatch(r"[0-9]+(\.[0-9]+)*", str(v))
                    for n, v in e["packages"].items())):
        raise ValueError(f'{upstream}: "python" is {{"interpreter": "/path/to/python", "packages": {{"name": "1.2.3"}}}}')
    return e


def python_command(python, what):
    """"raise" or "list", for sh. An image without that interpreter any more says so, alike in both lists."""
    path, wants = python["interpreter"], " ".join(f"{n}=={v}" for n, v in sorted(python["packages"].items()))
    return f"if [ -x {path} ]; then {path} -I -c {shlex.quote(PYTHON_CODE)} {what} {wants}; else echo {path} absent; fi"


def python_run(python):
    """Its RUN, in the JSON form, which holds a command of several lines."""
    return "RUN " + json.dumps(["/bin/sh", "-c", f"({python_command(python, 'raise')}) >> {PKGS}"]) + "\n" if python else ""


def dockerfile(upstream, base, pm, user, digest, python=None):
    d, f = os.path.dirname(PKGS), PKGS
    return DOCKERFILE.format(base=base, upgrade=UPGRADE[pm].format(d=d, f=f), python=python_run(python),
                             user=f"USER {user}\n" if user else "", label=LABEL, upstream=upstream, digest=digest, no_paths=NO_PATHS)


def build(upstream, base, pm, user, digest, tag, day, python=None):
    tmp = tempfile.mkdtemp(prefix="image-patch.")
    try:
        with open(os.path.join(tmp, "Dockerfile"), "w", encoding="utf-8") as f:
            f.write(dockerfile(upstream, base, pm, user, digest, python))
        rc, out, err = run(["docker", "build", "-q", "--build-arg", f"PATCH_DAY={day}", "-t", tag, tmp], BUILD_TIMEOUT)
        return rc == 0, why_failed(err or out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def why_failed(text):
    """apt's and apk's own error lines, which BuildKit prints before its summary: the last 400 characters lost them
    (a 404 from a mirror was logged as "-----" and the summary). Else the end of the output."""
    errs = [ln.strip() for ln in text.splitlines()
            if " E: " in ln or ln.lstrip().startswith(("E: ", "ERROR: ", "WARNING: "))]
    return " | ".join(dict.fromkeys(errs))[-600:] or text.strip()[-400:]


def fingerprint(ref):
    rc, out, _ = run(["docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", ref, PKGS], 120)
    return hashlib.sha256(out.encode()).hexdigest()[:16] if rc == 0 and out.strip() else None


def upstream_fingerprint(ref, pm, python=None):
    """The same fingerprint, of the upstream image's own packages: listed by the commands a build writes them with."""
    rc, out, _ = run(["docker", "run", "--rm", "--network", "none", "--user", "0", "--entrypoint", "sh", ref, "-c",
                      PKG_LIST[pm] + (" && " + python_command(python, "list") if python else "")], 120)
    return hashlib.sha256(out.encode()).hexdigest()[:16] if rc == 0 and out.strip() else None


def build_plain(upstream, base, digest, tag):
    """patched/<upstream>'s candidate as the upstream image itself, labels only (2b)."""
    tmp = tempfile.mkdtemp(prefix="image-patch.")
    try:
        with open(os.path.join(tmp, "Dockerfile"), "w", encoding="utf-8") as f:
            f.write(PLAIN.format(base=base, label=LABEL, upstream=upstream, digest=digest, no_paths=NO_PATHS))
        rc, out, err = run(["docker", "build", "-q", "-t", tag, tmp], 300)
        return rc == 0, why_failed(err or out)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# -- one upstream image ----------------------------------------------------------------------------------------------
class Job:
    """One upstream image of the list, the containers that run it, and its part of the state. Its entry is the
    containers' names, or an object (image_patch.json's _entries says what each key means)."""

    KEYS = {"containers", "layer", "group", "database", "wait", "probes", "game", "keep_previous", "python"}

    def __init__(self, upstream, entry, state):
        e = entry if isinstance(entry, dict) else {"containers": entry}
        unknown = set(e) - self.KEYS
        if unknown:
            raise ValueError(f"{upstream}: unknown keys in its entry: {', '.join(sorted(unknown))}")
        self.upstream, self.ref, self.names = upstream, patched_ref(upstream), list(e["containers"])
        self.layer, self.group = e.get("layer", True), e.get("group")
        self.python = python_entry(upstream, e.get("python"))
        if self.python and not self.layer:
            raise ValueError(f'{upstream}: "python" needs our layer, and "layer" is false')
        self.db, self.game = e.get("database"), e.get("game", False)
        self.wait, self.keep_previous = e.get("wait", DB_WAIT), e.get("keep_previous", True)
        self.backup = None                          # where tonight's database backup is
        self.old, self.all = [], state              # the tags a move by hand leaves; every image's state
        self.st = state.setdefault(self.ref, {})
        self.st.setdefault("failed", [])            # [digest, packages]: builds that failed on their packages
        self.st.setdefault("failed_releases", [])   # digests: releases that failed, whatever the packages
        self.switched, self.waiting, self.missing = [], [], []
        self.releases = {}                          # container -> the publisher's release it really runs
        self.restarts = {}                          # container -> how often Docker had restarted it before tonight
        self.blocked = False
        self.key = self.plain = None                # the candidate, once prepare() has built it
        self.new = False
        self.pulled = True
        self.go, self.skip = [], []

    @property
    def cur(self):
        return self.st.get("current") or {}

    def look(self):
        self.switched, self.waiting, self.missing, self.releases = [], [], [], {}
        for n in self.names:
            c = inspect(n)
            if c is None:
                self.missing.append(n)
            elif (c.get("Config") or {}).get("Image") == self.ref:
                self.switched.append(n)
                self.releases[n] = release_of(c)
                self.restarts[n] = c.get("RestartCount") or 0
                self.st.setdefault("compose", {})[n] = compose_of(c)
            else:
                self.waiting.append(n)

    def up(self, name, start=True):
        """Recreate it on the image the tag means now, and look that it is."""
        ok, why = compose_up(name, start, (self.st.get("compose") or {}).get(name))
        if ok and behind(inspect(name), self.ref):
            return False, "compose left it on another image than its tag's"
        return ok, why

    def made(self, record):
        """The containers made on that release, whether or not they started: from there an app may have changed its data."""
        return [n for n in self.switched if release_of(inspect(n) or {}) == record["digest"]]

    def missing_now(self):
        """The containers compose took away and never made again: nothing says how far the new one got."""
        return [n for n in self.switched if inspect(n) is None]

    @property
    def release(self):
        """Whether the candidate is another release than any container runs, not only newer packages on the same one: what
        a database needs a backup for."""
        return any(r != self.key[0] for r in self.releases.values() or [self.cur.get("digest")])

    def drop_candidate(self):
        run(["docker", "rmi", tagged(self.ref, "candidate")], 120)

    def record(self, day):
        """What the tag holds now. The manifest too: a tag someone or something moved isn't the build the state says."""
        return {"digest": self.key[0], "pkgs": self.key[1], "at": day, "plain": self.plain}


def patch(upstream, entry, state, mode, day, sleep=time.sleep, pull_retries=None, persist=lambda: None):
    """The run for one upstream image and the containers that use it; returns an exit code (see the docstring).
    persist() writes the state to disk: called wherever a cut-off run would otherwise leave it wrong."""
    return patch_group([Job(upstream, entry, state)], mode, day, sleep, pull_retries, persist)


def groups(images):
    """The list as [(upstream, entry), ...] per group, in its order; an image with no group is one by itself."""
    out = {}
    for up, entry in images.items():
        g = entry.get("group") if isinstance(entry, dict) else None
        out.setdefault(("group", g) if g else ("image", up), []).append((up, entry))
    return list(out.values())


def patch_group(jobs, mode, day, sleep=time.sleep, pull_retries=None, persist=lambda: None):
    for j in jobs:
        j.look()
    if mode == "check":
        code = 0
        for n in [n for j in jobs for n in j.switched + j.waiting]:
            if jobs[0].game and stopped_well(inspect(n)):
                log(f"{n}: ok (stopped, as a game is until someone plays)")
                continue
            ok, why = check_now(n, sleep)
            log(f"{n}: {'ok' if ok else 'FAILING'} ({why})")
            code = code or (0 if ok else 3)
        for n in [n for j in jobs for n in j.missing]:
            log(f"{n}: FAILING (not here)")
            code = 3
        return code
    if mode == "plan":
        for j in jobs:
            plan(j)
        return 0
    if mode == "build":
        on = [(j.ref, n) for j in jobs for n in j.switched]
        if on:
            # The tag would move under containers that already run it, and the state would call a build nobody checked
            # current: the next night says "nothing new", and a rollback goes to it.
            for ref, n in on:
                log(f"{ref}: not built: {n} already on it, so the nightly run is what moves it")
            return 3
        odd = [j.ref for j in jobs if j.st.get("pending") or j.st.get("held") or (j.db and j.missing)]
        if odd:                     # a database app that isn't here could come back on a release with no backup before it
            log(f"{', '.join(odd)}: not built: not settled, or a container of it isn't here")
            return 3
    if mode == "run" and not settle_move(jobs, sleep, persist):
        return 7
    if mode == "run" and not any(j.st.get("pending") or j.st.get("held") for j in jobs):
        free_autoheal([n for j in jobs for n in j.names])       # left by a run cut off after it had settled the app
    codes = [0]
    if any(j.st.get("pending") for j in jobs):
        codes = [resume(jobs, sleep, persist)]
        if any(j.st.get("pending") for j in jobs):  # not back yet: said, and tried again tomorrow, before anything new
            return worst(codes)
        for j in jobs:
            j.look()
    if mode == "run" and jobs[0].game:
        codes.append(remake_game(jobs[0], persist))
    held = look_again([j for j in jobs if j.st.get("held")], sleep, persist)
    if held:
        return worst(codes + [held])
    gone = [n for j in jobs for n in j.missing] if mode == "run" else []
    if gone:
        log(f"{', '.join(gone)}: not here (taken down?)")
        if len(jobs) > 1 or any(j.db or not j.switched for j in jobs):
            # Its image would be moved with nothing to check it on, and an app's next start would be on a new release
            # with no backup of its database.
            log(f"{', '.join(j.ref for j in jobs)} left alone")
            return worst(codes + [3])
        codes.append(3)
    if mode == "run" and any(j.db and j.waiting for j in jobs):
        return waited(jobs[0].ref, [n for j in jobs for n in j.waiting], mode, worst(codes))
    if not room(jobs):
        return worst(codes + [3])
    ready = [prepare(j, mode, day, sleep, pull_retries) for j in jobs]
    new = [j for j in jobs if j.new]
    if len(jobs) > 1 and new and (any(ready) or any(j.blocked or not j.pulled for j in jobs)):
        for j in new:
            j.drop_candidate()
        log(f"{', '.join(j.ref for j in jobs)}: updated together, and not all of them can be tonight: left alone")
        if all(j.pulled for j in jobs):
            codes.append(3)                         # a blocked one says 0 by itself, and this would go unseen
    elif new and disk_free() < ROOM_LEFT:
        log(f"{', '.join(j.ref for j in new)}: bigger than expected: {disk_free() / 1e9:.0f} GB free with it here, and "
            f"{ROOM_LEFT / 1e9:.0f} GB must stay free")
        codes.append(leave(new, 3))
    elif new and new[0].game:
        codes.append(change_game(new[0], day, persist))
    elif new:
        codes.append(apply(jobs, new, day, sleep, persist))
    else:
        codes += [catch_up(j, sleep, persist) for j, c in zip(jobs, ready) if c == 0 and not j.game]
    code = worst(codes + ready + [0 if j.pulled else 6 for j in jobs])
    if mode == "build" and code == 0:
        for j in jobs:
            moved(j)
    for j in jobs:
        code = waited(j.ref, j.waiting, mode, code)
    return code


def moved(job):
    """Built for a move to another tag by hand. From here its database changes when compose starts it, so docker-autoheal
    stays off it, and the state keeps the backup and the old tag, until a night finds it well (settle_move)."""
    if not (job.old and job.db):
        return
    job.st["moved"] = {"at": time.strftime("%F"), "backup": job.backup, "from": job.old}
    hold_autoheal(job.names)
    log(f"{job.ref}: now, not later (the backup is from this moment): change the compose file, docker compose up -d, "
        f"image-patch --check. {move_note(job)}")


def move_note(job):
    m = job.st["moved"]
    return (f"Backup: {m['backup']}. Last good version: {', '.join(m['from'])}. "
            f"Going back takes both: {RUNBOOK}")


def settle_move(jobs, sleep, persist):
    """False while an app moved by hand isn't well: nothing touches it, and the run fails with its backup named."""
    fine = True
    for j in jobs:
        if not j.st.get("moved"):
            continue
        if j.waiting and not j.switched and not j.missing:
            log(f"{j.ref}: built on {j.st['moved']['at']} and not started: its backup is old by now, so run --build-only "
                "again right before you start it")
        elif j.waiting or j.missing or not all(check_now(n, sleep)[0] for n in j.switched):
            log(f"{j.ref}: failing since it was moved here by hand, so nothing was changed. {move_note(j)}")
            hold_autoheal(j.names)
            fine = False
            continue
        else:
            j.st["last_backup"] = j.st["moved"]["backup"]
        j.st.pop("moved")
        persist()
    return fine


def room(jobs):
    """Whether a new copy of each of these images would leave ROOM_LEFT free, before anything is pulled. Every layer is
    taken as new, so it can only be too careful. Asked per image or group, not per night: one that passes frees its old
    copy before the next is pulled."""
    need, free = sum(copy_size(j) for j in jobs), disk_free()
    if free - need >= ROOM_LEFT:
        return True
    log(f"{', '.join(j.ref for j in jobs)}: not updated: {free / 1e9:.0f} GB free, a new copy can take "
        f"{need / 1e9:.0f} GB, and {ROOM_LEFT / 1e9:.0f} GB must stay free")
    return False


def copy_size(job):
    rc, out, _ = run(["docker", "image", "inspect", "-f", "{{.Size}}", job.upstream], 60)
    return int(out) if rc == 0 and out.strip().isdigit() else UNKNOWN_SIZE


def disk_free():
    return min(shutil.disk_usage(d).free for d in ("/", "/var/lib/docker", "/var/lib/containerd") if os.path.isdir(d))


def worst(codes):
    return next((c for c in ORDER if c in codes), 0)


def plan(job):
    cur, st = job.cur, job.st
    log(f"{job.ref}: built from {cur.get('digest', 'nothing yet')} (packages {cur.get('pkgs', '-')}"
        f"{', the upstream image as it is' if cur.get('plain') else ''}); "
        f"on it: {', '.join(job.switched) or 'none'}; still on upstream: {', '.join(job.waiting) or 'none'}")
    if disk_free() - copy_size(job) < ROOM_LEFT:
        log(f"{job.ref}: NO ROOM for a new copy: {disk_free() / 1e9:.0f} GB free, and it can take {copy_size(job) / 1e9:.0f}")
    good = st.get("good") or {}
    if good and good.get("digest") != cur.get("digest"):
        log(f"{job.ref}: last release that passed its checks: {good['digest']}")
    if st["failed_releases"]:
        log(f"{job.ref}: releases that failed and aren't tried again: {', '.join(d[7:19] for d in st['failed_releases'])}")
    if st.get("pending"):
        log(f"{job.ref}: a run was cut off while changing it; the next run puts it right first")
    if st.get("held"):
        log(held_note(job))
    for n in job.missing:
        log(f"{n}: not here")
    for n in job.switched:
        if behind(inspect(n), job.ref):
            log(f"{n}: runs an older build than {job.ref}")


def manifest(ref):
    """The image a tag means, as its platform's manifest: a rebuild served from BuildKit's cache gives the same image a
    new ID, and a comparison of IDs would then recreate containers for nothing."""
    out = ask(["docker", "image", "inspect", "--platform", PLATFORM, "-f", "{{.Descriptor.Digest}}", ref])
    if out and not out.startswith("sha256:"):
        raise Stop(f"{ref}: Docker here doesn't say which manifest an image is (the classic image store?)")
    return out


def runs(c):
    """The same, of what a container was made from."""
    lab = (c.get("Config") or {}).get("Labels") or {}
    m = (c.get("ImageManifestDescriptor") or {}).get("digest") or lab.get("com.docker.compose.image")
    if not m:
        raise Stop(f"{c.get('Name', 'a container')}: Docker doesn't say which image it was made from")
    return m


def release_of(c):
    """The publisher's release a container really runs, from the label our build gave its image. What the state or the
    tag says can differ: a recreate that failed, a person's own hand."""
    return ((c.get("Config") or {}).get("Labels") or {}).get(LABEL + ".digest")


def release_of_image(ref):
    return ask(["docker", "image", "inspect", "-f", '{{index .Config.Labels "' + LABEL + '.digest"}}', ref])


def image_of(name):
    """The image name a container was made from, as its compose file says it."""
    return ((inspect(name) or {}).get("Config") or {}).get("Image") or ""


def behind(c, ref):
    return c is not None and runs(c) != manifest(ref)


def kept(ref, name):
    """The tag that keeps the image a skipped container still runs, so it can be put back on it."""
    return tagged(ref, "kept-" + name)


def keep_image(name, ref):
    """Tag what this container runs, unless an earlier night already did."""
    own, c = kept(ref, name), inspect(name)
    if manifest(own) != runs(c):
        tag(c["Image"] if behind(c, ref) else ref, own)      # an ID can be gone after a cached rebuild; a tag can't


def put_back(name, job, sleep, persist):
    """Recreate one container on the image kept for it, which isn't its tag's: compose knows the image only by the tag,
    so the tag moves there for the recreate and back after. The state says so first, or a run cut off in between would
    leave the tag on the older image while the state calls the newer one current. In the middle of a change that goes
    back it says so already, and means the same image."""
    ref, st = job.ref, job.st
    moving = tagged(ref, "moving")
    mine = not st.get("pending")
    tag(ref, moving)
    if mine:
        st["pending"] = {"back": "moving", "at": time.strftime("%F"), "name": name, "ran": [name]}
        persist()
    tag(kept(ref, name), ref)
    try:
        ok, why = job.up(name)
        if ok:
            ok, why = wait_ok(name, sleep)
    finally:
        tag(moving, ref)
    if mine:
        st.pop("pending")
        persist()
    if (st.get("pending") or {}).get("back") != "moving":       # else it is the way back's own, until that is over
        run(["docker", "rmi", moving], 60)
    return ok, why


def network_ok(upstream):
    """Whether this machine can reach the image's registry and its own Docker, asked when a check has just failed: an
    app that fails because the VM's network or DNS is down says nothing about its release."""
    if run(["docker", "version", "-f", "{{.Server.Version}}"], 60)[0]:
        return False
    first = upstream.split("/")[0]
    host = first if "/" in upstream and ("." in first or ":" in first) else "docker.io"
    url = f"https://{'registry-1.docker.io' if host == 'docker.io' else host}/v2/"
    for _ in range(2):
        try:
            urllib.request.urlopen(url, timeout=10).close()
            return True
        except urllib.error.HTTPError:              # 401 without a token: it answers, which is the question
            return True
        except (OSError, ValueError):
            continue
    return False


def resume(jobs, sleep, persist):
    """A run that was cut off (a reboot, the unit's time limit) between moving a tag and finishing the checks left
    "pending" in the state. The new build was never judged, so everything goes back to the one before it, and the run then
    tries the new build from the start. Unless an app had been made on a new release that changes its database, or isn't
    here to say whether it had: then it, and what is updated with it, can only go on."""
    open_ = [j for j in jobs if j.st.get("pending")]
    if any(j.st["pending"].get("backup") and (j.missing or j.made(j.st["pending"]["record"])) for j in open_):
        return finish(open_, sleep, persist)
    return worst([undo(j, sleep, persist) for j in open_])


def undo(job, sleep, persist):
    p, ref = job.st["pending"], job.ref
    log(f"{ref}: the run of {p.get('at')} was cut off while changing it: going back to the image before it")
    back = tagged(ref, p["back"])
    if not image_id(back):
        log(f"{ref}: the image before it is gone, so the containers stay as they are")
        job.st.pop("pending")
        persist()
        return 3
    tag(back, ref)
    code, there = 0, True
    for n in job.switched + job.missing:
        own, c, up = kept(ref, n), inspect(n), True         # own: an older image of its own, for one an earlier night skipped
        ran = n in p.get("ran", []) and not ((c or {}).get("State") or {}).get("Running")
        if image_id(own) and not (p["back"] == "previous" or p.get("name") == n):
            continue
        if c is not None and runs(c) == (manifest(own) or manifest(ref)):
            if not ran:
                continue
            up, why = start_again(n)
            ok, why = wait_ok(n, sleep) if up else (False, why)
        elif image_id(own):
            ok, why = put_back(n, job, sleep, persist)
        else:
            ok, why = job.up(n)
            if ok:
                ok, why = wait_ok(n, sleep)
        log(f"{n}: {'back and ok' if ok else 'STILL FAILING'} on the image before the cut-off run ({why})")
        code, there = code if ok else 2, there and up and is_back(n, ref)
    settle(job, there, p["back"], persist)
    return code


def is_back(name, ref):
    """Whether a container that had to go back is on the image it had: its own kept one, or its tag's."""
    c = inspect(name)
    return c is not None and runs(c) == (manifest(kept(ref, name)) or manifest(ref))


def settle(job, there, back, persist):
    """A way back is over once every container is on its old image, well or not. Until then it stays in the state, or the
    next night would take the release that failed for one someone chose."""
    if there:
        job.st.pop("pending", None)
        free_autoheal(job.names)
    persist()
    if there and back != "previous":
        run(["docker", "rmi", tagged(job.ref, back)], 60)


def finish(jobs, sleep, persist):
    log(f"{', '.join(j.ref for j in jobs)}: the run of {jobs[0].st['pending'].get('at')} was cut off after the new "
        "release had started: going on with it, since its database may have changed")
    records = {j.ref: j.st["pending"]["record"] for j in jobs}
    names = [(j, n) for j in jobs for n in j.switched + j.missing]
    bad = next((j.ref for j in jobs if manifest(j.ref) != records[j.ref]["manifest"]), None)
    if bad:
        log(f"{bad}: its tag isn't on the build that was started, so nothing is made from it")
    beside = sorted({n for j in jobs for n in j.st["pending"].get("beside", [])})
    with autoheal_held([n for _, n in names] + beside) as held:
        for j, n in names if not bad else []:
            c = inspect(n)
            ok, why = j.up(n) if c is None or behind(c, j.ref) else start_again(n, only="created")
            if ok:                  # one that ran and is stopped can be a person putting its data back: not started
                ok, why = wait_ok(n, sleep, patient=max(j.wait, 1))
            log(f"{n}: {'ok' if ok else 'FAILED'} on the new {j.ref} ({why})")
            if not ok:
                bad = n
                break
        for n in beside if not bad else []:         # updated with them, though nothing of its own was new
            ok, why = wait_ok(n, sleep, patient=max(j.wait for j in jobs) or 1)
            if not ok:
                log(f"{n}: FAILED beside {', '.join(j.ref for j in jobs)} ({why})")
                bad = n
                break
        held.stay = bool(bad)
    if bad:
        return hold(jobs, records, bad, persist)
    passed(jobs, records, persist)
    return 0


def held_note(job):
    h = job.st["held"]
    was = h.get("from") or {}
    return (f"{job.ref}: release {h['to']['digest'][7:19]} failed on {h['at']} ({h['failed']}) after its database may have "
            f"changed, so nothing was put back. Backup: {h['backup']}. Last good version: {was.get('digest', 'unknown')}"
            f"{', here as ' + tagged(job.ref, 'previous') if job.keep_previous or not h.get('late') else ''}. "
            f"Going back takes both: {RUNBOOK}")


def hold(jobs, records, name, persist):
    """Leave it, and what was updated with it, on the release that failed: one save for all of them."""
    for j in jobs:
        st, record = j.st, records[j.ref]
        beside = (st.get("pending") or {}).get("beside", [])
        hold_autoheal(j.names + beside)                      # "left alone" goes for docker-autoheal too, until look_again
        late = j.cur.get("digest") == record["digest"]          # it followed the app's other containers another night
        backup = (st.get("pending") or {}).get("backup") or "none needed"
        st["held"] = {"at": time.strftime("%F"), "to": record, "from": st.get("previous") if late else st.get("current"),
                      "backup": backup, "failed": name, "late": late, "beside": beside}
        if backup != "none needed":
            st["last_backup"] = backup
        st.pop("pending", None)
    persist()
    for j in jobs:
        log(held_note(j))
    return 7


def look_again(held, sleep, persist):
    """Apps left on a release that failed (one image, or a group's): nothing touches them until they are well, or until
    someone has gone back, which takes proof: every container on another release, and the tag too. A container the failed
    night never got to still runs the old build, and follows once the others are well (catch_up)."""
    if not held:
        return 0
    here = all(j.switched and not j.missing for j in held)
    beside = sorted({n for j in held for n in j.st["held"].get("beside", [])})
    on = [n for j in held for n in j.made(j.st["held"]["to"])]
    back = [j for j in held if manifest(j.ref) != j.st["held"]["to"]["manifest"]]
    if here and not on and back and all(j in back for j in held if j.db):
        for j in held:
            if j not in back:                       # of its group, never recreated: only its tag had moved
                tag(tagged(j.ref, "previous"), j.ref)
            bad = j.st.pop("held")["to"]["digest"]
            log(f"{j.ref}: no longer on release {bad[7:19]}: someone went back, so it isn't tried again")
            j.st["failed_releases"] = (j.st["failed_releases"] + [bad])[-10:]
            free_autoheal(j.names + beside)
        persist()
    elif here and on and not back and all(check_now(n, sleep)[0] for n in [n for j in held for n in j.switched] + beside):
        records = {j.ref: j.st.pop("held")["to"] for j in held}
        for j in held:
            log(f"{j.ref}: well again on release {records[j.ref]['digest'][7:19]}")
            free_autoheal(j.names + beside)
        passed(held, records, persist)
    else:
        for j in held:
            hold_autoheal(j.names + beside)
            log(held_note(j))
        return 7
    return 0


def prepare(job, mode, day, sleep, pull_retries):
    """Pull the upstream image and build the candidate; job.new says whether it is one to change to."""
    ref, st, upstream, cur = job.ref, job.st, job.upstream, job.cur
    digest, pulled, why = pull(upstream)
    # A registry's passing refusal (one of many pulls, for no reason given): once more, a minute later. The retries are
    # shared by the run (main's pull_retries), so a registry that's down all night costs 2 minutes, not one per image.
    budget = pull_retries if pull_retries is not None else {"left": PULL_RETRIES}
    if not pulled and budget["left"] > 0:
        budget["left"] -= 1
        log(f"{ref}: pull of {upstream} failed, once more in {BUILD_RETRY_WAIT} s: {why}")
        sleep(BUILD_RETRY_WAIT)
        digest, pulled, why = pull(upstream)
        if not pulled:
            log(f"{ref}: pull of {upstream} failed again: {why}; working from the copy here")
    elif not pulled:
        log(f"{ref}: pull of {upstream} failed: {why}; working from the copy here (this run's retries are used up)")
    job.pulled = pulled
    if not digest:
        log(f"{ref}: upstream {upstream} isn't here and couldn't be pulled")
        return 3
    if mode == "build" and job.waiting and all(image_of(n).startswith("patched/") for n in job.waiting):
        # The list names another tag of what they run (a pin moved by hand, a new major version): this one is an update,
        # and compose starts it, not this job. moved() and settle_move() keep its backup and its way back together.
        job.old = sorted({image_of(n) for n in job.waiting})
        odd = [r for r in job.old if any(job.all.get(r, {}).get(k) for k in ("pending", "held", "moved"))]
        if odd:
            log(f"{ref}: not built: {', '.join(odd)} isn't settled. Put its tag back in the list and settle that first")
            return 3
        log(f"{ref}: {', '.join(job.waiting)} run {', '.join(job.old)}: a move to another tag, so this is the newest {upstream}")
        if job.db:
            job.backup = back_up(job)
            if not job.backup:
                log(f"{ref}: no good backup of its database, so not built")
                return 3
    elif mode == "build" and job.waiting:
        # Switching must not be an update: that would be one with no backup, no check and no way back. A newer release
        # comes with the next night, which has all three. (In this image store an image's ID is its digest.)
        in_use = {inspect(n)["Image"] for n in job.waiting}
        if len(in_use) > 1:
            log(f"{ref}: {', '.join(job.waiting)} run different releases of {upstream}: bring them to one first")
            return 3
        if digest.split("@")[1] not in in_use:
            digest = f"{digest.split('@')[0]}@{in_use.pop()}"
            log(f"{ref}: a newer {upstream} is out; built from the one in use, {digest.split('@')[1][7:19]}")
            if run(["docker", "pull", "-q", digest], 900)[0]:
                log(f"{ref}: which can't be pulled")
                return 3
    back = digest.split("@")[1]
    if (job.db and mode == "run" and back in st.get("left", []) and back not in st["failed_releases"]
            and any(r != back for r in job.releases.values())):
        st["failed_releases"] = (st["failed_releases"] + [back])[-10:]
        log(f"{ref}: the publisher went back to release {back[7:19]}, which this app has already left: not taken, since "
            "older code would start on a newer database. The next release after it is")
        return 3                                    # said once; from tomorrow it is a blocked release like any other
    if digest.split("@")[1] in st["failed_releases"]:
        # The release stays blocked until the publisher has another one, but the one in use still gets its
        # distribution's fixes: they are built on it instead.
        bad, in_use = digest.split("@")[1], set(job.releases.values()) or {cur.get("digest")}
        if in_use == {bad}:
            log(f"{ref}: release {bad[7:19]} had failed its checks, and runs now: someone took it, so it isn't blocked")
            st["failed_releases"].remove(bad)
        else:
            job.blocked = True
            in_use.discard(bad)
            old = cur.get("digest") if cur.get("digest") in in_use else in_use.pop() if len(in_use) == 1 else None
            log(f"{ref}: release {bad[7:19]} failed its checks before: not tried again" + (f"; {old[7:19]} stays" if old else ""))
            if not old or not job.layer:
                return 0
            digest = f"{digest.split('@')[0]}@{old}"
            if not image_id(digest) and run(["docker", "pull", "-q", digest], 900)[0]:
                log(f"{ref}: {old[7:19]} couldn't be pulled for its package fixes")
                job.pulled = False
                return 0
    if not job.layer:
        return prepare_plain(job, digest)
    pm = st.get("pm") if cur.get("digest") == digest.split("@")[1] else None       # a release can change its distribution
    pm = pm or pkg_manager(digest)
    if not pm:
        log(f"{ref}: {upstream} has neither apk nor apt-get: it can't be patched this way")
        return 3
    st["pm"] = pm
    cand = tagged(ref, "candidate")
    user = config_user(digest)
    ok, why = build(upstream, digest, pm, user, digest.split("@")[1], cand, day, job.python)
    if not ok:                      # a distribution mirror mid-sync (404) or stalled: once more, a minute later
        log(f"{ref}: build failed, once more in {BUILD_RETRY_WAIT} s: {why}")
        sleep(BUILD_RETRY_WAIT)
        ok, why = build(upstream, digest, pm, user, digest.split("@")[1], cand, day, job.python)
    if not ok:
        log(f"{ref}: build failed: {why}")
        return 3
    pkgs, theirs = fingerprint(cand), upstream_fingerprint(digest, pm, job.python)
    if not (pkgs and theirs):                       # "unknown" would look like a change tonight, and again tomorrow
        job.drop_candidate()
        log(f"{ref}: its package list couldn't be read: not changed")
        return 3
    # 2b: the upgrade changed nothing, so the publisher's own image already has every fix: use it as it is.
    plain = pkgs == theirs
    if plain:
        job.drop_candidate()
        ok, why = build_plain(upstream, digest, digest.split("@")[1], cand)
        if not ok:
            log(f"{ref}: the build of the upstream image as it is failed: {why}")
            return 3
    job.key, job.plain = [digest.split("@")[1], pkgs], plain
    same = is_current(job)
    if same or job.key in st["failed"]:
        job.drop_candidate()
        if job.key in st["failed"] and not same:
            log(f"{ref}: this build ({job.key[0][7:19]}, packages {pkgs}) failed its checks before: not tried again")
        else:
            log(f"{ref}: nothing new (upstream {job.key[0][7:19]}, packages {pkgs})")
        return 0
    job.new = True
    return 0


def is_current(job):
    cur, ref = job.cur, job.ref
    return bool(image_id(ref) and [cur.get("digest"), cur.get("pkgs")] == job.key and bool(cur.get("plain")) == job.plain
                and cur.get("manifest", manifest(ref)) == manifest(ref))


def prepare_plain(job, digest):
    """Publisher only ("layer": false): their image as it is, with our labels, and nothing to build on a night without
    a new one."""
    ref, d = job.ref, digest.split("@")[1]
    job.key, job.plain = [d, "publisher"], True
    if is_current(job):
        log(f"{ref}: nothing new (upstream {d[7:19]}, publisher only)")
        return 0
    if job.key in job.st["failed"]:
        log(f"{ref}: this build ({d[7:19]}, publisher only) failed its checks before: not tried again")
        return 0
    ok, why = build_plain(job.upstream, digest, d, tagged(ref, "candidate"))
    if not ok:
        log(f"{ref}: the build of the upstream image as it is failed: {why}")
        return 3
    job.new = True
    return 0


def apply(jobs, new, day, sleep, persist):
    """Move each new image's tag to its candidate and recreate the containers that pass their checks now; all of them go
    back if one fails. One that fails before the change is left on the image it runs and reported, and no longer holds up
    the others (nginx:alpine is one image for six apps). In a group, whose images belong together, and in an app whose
    containers share a database, nothing moves then."""
    group = len(jobs) > 1 or any(j.db for j in new)
    for j in jobs:
        for n in j.switched:
            ok, why = check_now(n, sleep)
            stuck = (ok and j.new and n in j.st.get("behind_failed", {}) and j.releases[n] != j.key[0]
                     and j.key[0] == j.cur.get("digest"))
            (j.go if ok and not stuck else j.skip).append(n)
            if stuck:               # taking it along would fail, and take the others back with it, at every package fix
                log(f"{n}: stays on an older release: it failed on {j.key[0][7:19]} before")
            elif not ok:
                log(f"{n}: failing before any change ({why}): left alone")
    skip, go = [n for j in jobs for n in j.skip], [n for j in jobs for n in j.go]
    if skip and (group or not go):
        return leave(new, 3)
    for j in new:
        if j.db and j.release and j.switched:
            j.backup = ready_for_release(j)
            if not j.backup:
                return leave(new, 3)
    records = {j.ref: j.record(day) for j in new}
    for j in new:
        if j.go and not image_id(j.ref):            # its tag is gone: what runs is what there is to go back to
            tag(inspect(j.go[0])["Image"], j.ref)
        before_move(j, records[j.ref], day)
    beside = [n for j in jobs if j not in new for n in j.go]
    for j in new:                   # all of them at once: a group is put right as a group
        if j.switched and j.had:
            j.st["pending"] = {"back": "previous", "at": day, "record": records[j.ref], "backup": j.backup,
                               "ran": j.go, "beside": beside}
    persist()
    for j in new:
        tag(tagged(j.ref, "candidate"), j.ref)
        j.drop_candidate()
        say_built(j)
        if not j.switched:
            j.st["current"] = records[j.ref]
    persist()
    if not any(j.switched for j in new):
        return 0
    patient = max((max(j.wait, 1) for j in new if j.backup), default=0)
    bad = None
    with autoheal_held(go if patient else []) as held:          # go: every member's, new or not
        for j in new:
            for n in j.go if not bad else []:
                ok, why = j.up(n)
                if ok:
                    ok, why = wait_ok(n, sleep, patient=patient)
                log(f"{n}: {'ok' if ok else 'FAILED'} on the new {j.ref} ({why})")
                if not ok:
                    bad = n
                    break
        for n in [n for j in jobs if j not in new for n in j.go] if not bad else []:
            was = next(j.restarts[n] for j in jobs if n in j.go)
            ok, why = wait_ok(n, sleep, patient=patient, was=was)
            if not ok:
                log(f"{n}: FAILED beside the new {', '.join(j.ref for j in new)} ({why})")
                bad = n
                break
        started = bool(bad) and any(j.backup and (j.missing_now() or j.made(records[j.ref])) for j in new)
        held.stay = started
    if not bad:
        passed([j for j in new if j.switched], records, persist)
        return 3 if skip else 0
    if started:
        # Old code on a changed database is how data gets lost: nobody goes back by themselves.
        return hold([j for j in new if j.switched], records, bad, persist)
    if any(bad in j.go and behind(inspect(bad), j.ref) for j in new):
        log(f"{bad}: compose never made it on the new image, so the failure isn't held against the build")
    else:
        block(new)
    for j in new:                   # a run cut off from here on goes on going back
        if j.st.get("pending"):
            j.st["pending"] = {"back": "previous", "at": day, "ran": j.go}
    persist()
    return worst([go_back(j, j.had, sleep, persist) for j in new])


def ready_for_release(job):
    """The backup a new release on this database starts from, or None, and why is in the log: too late in this run, an
    autoheal that would restart it halfway, no good backup, or no room left after it."""
    late = f"{job.ref}: too late in this run to start a database update: tomorrow"
    if time.monotonic() + job.wait + 900 > ENDS:
        return log(late)
    if not autoheal_knows():
        return log(f"{job.ref}: docker-autoheal here is too old to keep off it (README, Unhealthy containers), so no update")
    backup = back_up(job)
    if not backup:
        return log(f"{job.ref}: no good backup of its database, so no update")
    if disk_free() < ROOM_LEFT:
        return log(f"{job.ref}: its backup leaves {disk_free() / 1e9:.0f} GB free, and {ROOM_LEFT / 1e9:.0f} GB must stay free")
    if time.monotonic() + job.wait + 900 > ENDS:
        return log(late)
    return backup


def leave(new, code):
    for j in new:
        j.drop_candidate()
        log(f"{j.ref} left alone")
    return code


def before_move(job, record, day):
    """What must be there before the tag moves: every image that something may have to go back to."""
    ref = job.ref
    record["manifest"] = manifest(tagged(ref, "candidate"))
    job.had = image_id(ref)
    for n in job.skip:
        keep_image(n, ref)
    for n in job.go:
        if behind(inspect(n), ref):
            keep_image(n, ref)
        elif image_id(kept(ref, n)):    # left by a run cut off after the container had caught up: not what it runs
            run(["docker", "rmi", kept(ref, n)], 60)
    if job.had:
        # -previous is what the way back in the log names: what the containers run, if the tag has moved from under them
        off = job.switched and all(behind(inspect(n), ref) for n in job.switched)
        tag(kept(ref, job.switched[0]) if off else ref, tagged(ref, "previous"))


def say_built(job):
    ref, cur = job.ref, job.cur
    was = f", was packages {cur.get('pkgs')}" if cur else ""
    if not job.layer:
        log(f"{ref}: {job.upstream} {job.key[0][7:19]}, the publisher's image as it is"
            + (f", was {cur['digest'][7:19]}" if cur else ""))
    elif job.plain:
        log(f"{ref}: {job.upstream} {job.key[0][7:19]} already has every {job.st.get('pm')} fix: its own image as it is, "
            f"no layer added (packages {job.key[1]}){was}")
    else:
        log(f"{ref}: built from {job.upstream} {job.key[0][7:19]} with {job.st.get('pm')} upgrades (packages "
            f"{job.key[1]}){was}")


def passed(jobs, records, persist):
    """The new builds are the good ones: all of it in the state first, then what only the change needed goes."""
    for j in jobs:
        st, record = j.st, records[j.ref]
        if j.cur and j.cur.get("digest") != record["digest"]:
            st["previous"] = j.cur
            st["left"] = [d for d in st.get("left", []) if d not in (j.cur["digest"], record["digest"])][-20:] + [j.cur["digest"]]
        st["current"] = st["good"] = record
        st.pop("pending", None)
    persist()
    for j in jobs:
        for n in j.switched:
            if not behind(inspect(n), j.ref):
                run(["docker", "rmi", kept(j.ref, n)], 60)
        if not j.keep_previous:
            # Its digest is in the state ("previous") and the registry still has it: no second copy of the biggest.
            run(["docker", "rmi", tagged(j.ref, "previous")], 120)
            run(["docker", "image", "prune", "-f"], 600)


def change_game(job, day, persist):
    """A game server's image (one that stays stopped until someone plays). One that runs is left alone tonight. A
    stopped one is recreated on the new image and stays stopped, so nothing can be checked: instead, the image it was last
    played on is kept (...-played) until a newer one has been played."""
    ref, st = job.ref, job.st
    seen = {n: inspect(n) or {} for n in job.switched}
    up = [n for n, c in seen.items() if (c.get("State") or {}).get("Running")]
    if up:
        log(f"{', '.join(up)}: running, so a new {ref} waits for a night it isn't")
        job.drop_candidate()
        return 0
    for c in seen.values():
        began, ended = (when((c.get("State") or {}).get(k)) or 0 for k in ("StartedAt", "FinishedAt"))
        if began > 0 and ended - began >= PLAYED:                 # one that died as it started isn't one to go back to
            tag(c["Image"], tagged(ref, "played"))
    record = dict(job.record(day), manifest=manifest(tagged(ref, "candidate")))
    tag(tagged(ref, "candidate"), ref)
    job.drop_candidate()
    say_built(job)
    st["remaking"] = job.switched                   # for a run cut off while compose has the old one away
    persist()
    for n in job.switched:
        ok, why = job.up(n, start=False)
        log(f"{n}: {'on the new image, still stopped' if ok else 'FAILED to be made on the new image'}"
            f"{'' if ok else f' ({why})'}")
        if not ok:
            return 3                                # the state still says the old build, so tomorrow tries again
    st["current"] = record
    st.pop("remaking")
    persist()
    return 0


def remake_game(job, persist):
    """A game a cut-off run took away and never made again: made now, and stopped, as it was."""
    code = 0
    for n in [n for n in job.st.get("remaking") or [] if n in job.missing]:
        ok, why = job.up(n, start=False)
        log(f"{n}: gone since a run was cut off: {'made again, stopped' if ok else f'FAILED to be made again ({why})'}")
        code = code if ok else 3
    if not code and job.st.pop("remaking", None):
        persist()
        job.look()
    return code


def block(jobs):
    """Remember what failed. A new release is blocked itself, so tomorrow's package fix doesn't bring it back; when only
    the packages changed, that build alone is. Neither when this machine's own network is what's down."""
    if not all(network_ok(j.upstream) for j in jobs):
        log(f"{', '.join(j.ref for j in jobs)}: this machine can't reach the registry or its own Docker, so the failure "
            "isn't held against the build: it is tried again")
        return
    for j in jobs:
        if j.key[0] != j.cur.get("digest"):         # else it is the release in use, and only its packages are new
            j.st["failed_releases"] = (j.st["failed_releases"] + [j.key[0]])[-10:]
        else:
            j.st["failed"] = (j.st["failed"] + [j.key])[-10:]


# -- databases ---------------------------------------------------------------------------------------------------------
def hold_autoheal(names):
    """docker-autoheal restarts an unhealthy container within 30 s, which would cut a database change short: a file per
    container keeps it off (README, Unhealthy containers), through a reboot too, until the app is settled."""
    os.makedirs(HOLD, exist_ok=True)
    for n in names:
        with open(os.path.join(HOLD, n), "w", encoding="utf-8") as f:
            f.write("held")


def autoheal_knows():
    try:
        with open(AUTOHEAL, encoding="utf-8") as f:
            return HOLD in f.read()
    except FileNotFoundError:
        return True                                 # none here


def free_autoheal(names):
    for n in names:
        try:
            os.remove(os.path.join(HOLD, n))
        except OSError:
            pass


class autoheal_held:
    """Off while a new release changes a database. It stays off if that fails or is cut off: the next run settles it."""

    def __init__(self, names):
        self.names, self.stay = names, False

    def __enter__(self):
        hold_autoheal(self.names)
        return self

    def __exit__(self, kind, *a):
        if not (self.stay or kind):
            free_autoheal(self.names)


class NoBackup(Exception):
    pass


def run_to_file(cmd, path, timeout=3600):
    """A dump's bytes straight to a file."""
    with open(path, "wb") as f:
        try:
            p = subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as e:
            raise NoBackup(f"{cmd[2]}: {type(e).__name__}") from e
    if p.returncode or not os.path.getsize(path):
        raise NoBackup(f"{cmd[2]}: exit {p.returncode}, {os.path.getsize(path)} bytes: "
                       + p.stderr.decode("utf-8", "replace").strip()[-300:])


def read_from_file(cmd, path, timeout=3600):
    with open(path, "rb") as f:
        try:
            p = subprocess.run(cmd, stdin=f, capture_output=True, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as e:
            raise NoBackup(f"reading {path}: {type(e).__name__}") from e
    if p.returncode:
        raise NoBackup(f"{path} can't be read back: " + p.stderr.decode("utf-8", "replace").strip()[-300:])
    return p.stdout.decode("utf-8", "replace")


def copy_sqlite(src, folder):
    """A consistent copy of a live SQLite file through its own backup API, read back whole. Never through a link: the
    app can write in that folder, and root would follow it to any file of the host's."""
    paths = (src, src + "-wal", src + "-journal", *map(str, pathlib.PurePath(src).parents))

    def no_links():
        for p in paths:
            if os.path.islink(p):
                raise NoBackup(f"{p} is a link: name the real file in the list")
    no_links()
    if not os.path.isfile(src):
        raise NoBackup(f"{src}: no such file")
    was = os.lstat(src)
    dst = os.path.join(folder, os.path.basename(src))
    if os.path.exists(dst):
        raise NoBackup(f"{dst}: two files of one name")
    a = sqlite3.connect(f"file:{urllib.request.pathname2url(src)}?mode=ro", uri=True, timeout=60)
    b = sqlite3.connect(dst)
    until = time.monotonic() + 600

    def give_up(*_):                                # Python tries a locked file again for ever
        if time.monotonic() > until:
            raise NoBackup(f"{src}: still locked after 10 minutes")
    try:
        a.backup(b, progress=give_up)
        found = b.execute("PRAGMA quick_check").fetchone()[0]
        tables = b.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    finally:
        a.close()
        b.close()
    if found != "ok" or not tables:
        raise NoBackup(f"{src}: the copy has {tables} tables and quick_check says {found}")
    no_links()                                      # nor swapped for one meanwhile
    st = os.lstat(src)
    if (st.st_dev, st.st_ino) != (was.st_dev, was.st_ino):
        raise NoBackup(f"{src}: another file took its place during the copy")
    if hasattr(os, "chown"):
        os.chown(dst, st.st_uid, st.st_gid)         # so a copy put back belongs to the app
    os.chmod(dst, st.st_mode & 0o777)


def dump_postgres(spec, folder):
    c, db = spec["container"], spec["db"]
    out = os.path.join(folder, db + ".dump")
    run_to_file(["docker", "exec", c, "sh", "-c", 'exec pg_dump -U "$POSTGRES_USER" -d "$1" -Fc', "sh", db], out)
    if "TABLE DATA" not in read_from_file(["docker", "exec", "-i", c, "pg_restore", "--list"], out):
        raise NoBackup(f"{out}: no table data in it")
    read_from_file(["docker", "exec", "-i", c, "pg_restore", "-f", "/dev/null"], out)         # the data too, to its end
    run_to_file(["docker", "exec", c, "sh", "-c", 'exec pg_dumpall -U "$POSTGRES_USER" --roles-only'],
                os.path.join(folder, "roles.sql"))


# The password goes in by a file descriptor bash makes, never on a command line.
MONGO = ('exec {tool} --quiet --username "$MONGO_INITDB_ROOT_USERNAME" --authenticationDatabase admin '
         "--config <(printf \"password: '%s'\\n\" \"$MONGO_INITDB_ROOT_PASSWORD\") --archive --gzip{more}")


def dump_mongo(spec, folder):
    """The archive's head is read by the dry run, and the rest by unpacking it to its end, which its checksum covers."""
    out = os.path.join(folder, "mongo.archive.gz")
    run_to_file(["docker", "exec", spec["container"], "bash", "-c", MONGO.format(tool="mongodump", more="")], out)
    read_from_file(["docker", "exec", "-i", spec["container"], "bash", "-c",
                    MONGO.format(tool="mongorestore", more=" --dryRun")], out)
    try:
        with gzip.open(out) as f:
            while f.read(1 << 20):
                pass
    except (OSError, EOFError, zlib.error) as e:
        raise NoBackup(f"{out}: cut short or damaged: {e}") from e


def back_up(job):
    """The app's database, now, before a new release starts on it: the folder it is in, or None when any part of it
    failed or can't be read back. The newest KEEP_BACKUPS stay."""
    top = os.path.join(BACKUPS, re.sub(r"[^\w.-]+", "_", job.ref.removeprefix("patched/")))
    folder = os.path.join(top, time.strftime("%Y%m%d-%H%M%S"))
    while os.path.exists(folder):
        folder += "b"
    done, folder = folder, folder + ".part"         # its name says whether it is whole: a killed run's isn't kept
    old = os.umask(0o077)
    try:
        for d in glob.glob(os.path.join(glob.escape(top), "*.part")):
            shutil.rmtree(d)
        os.makedirs(folder)
        for f in job.db.get("sqlite", []):
            copy_sqlite(f, folder)
        for key, dump in (("postgres", dump_postgres), ("mongo", dump_mongo)):
            if key in job.db:
                dump(job.db[key], folder)
        if not os.listdir(folder):
            raise NoBackup("its entry names no database")
        with open(os.path.join(folder, "version.json"), "w", encoding="utf-8") as f:
            json.dump({"image": job.upstream, "containers": job.names, "current": job.cur,
                       "runs": job.releases or {n: release_of(inspect(n) or {}) or image_of(n) for n in job.names}}, f, indent=1)
        os.rename(folder, done)
    except (NoBackup, OSError, sqlite3.Error) as e:
        log(f"{job.ref}: backup failed: {e}")
        shutil.rmtree(folder, ignore_errors=True)
        return None
    finally:
        os.umask(old)
    folder = done
    named = {(job.st.get(k) or {}).get("backup") for k in ("held", "pending", "moved")} | {job.st.get("last_backup")}
    for d in sorted(os.listdir(top))[:-KEEP_BACKUPS]:
        if os.path.join(top, d) not in named:       # never one the state, and so the alert's log line, still names
            shutil.rmtree(os.path.join(top, d), ignore_errors=True)
    size = sum(os.path.getsize(os.path.join(folder, f)) for f in os.listdir(folder))
    log(f"{job.ref}: database backed up to {folder} ({size / 1e6:.1f} MB)")
    return folder


# -- what has no updater ------------------------------------------------------------------------------------------------
def passing(c):
    """Gone since it was listed (inspect says None only for that), or going by itself when it ends."""
    return c is None or bool((c.get("HostConfig") or {}).get("AutoRemove"))


def coverage(conf, host):
    """Every container here must be on this list, or named under "coverage" with what updates it instead or why nothing
    does. A new app isn't picked up by itself: without this it would silently never be updated.
    "report" only says so; "enforce" fails the run (8)."""
    cov = (conf.get("coverage") or {}).get(host)
    if not cov:
        return 0
    rc, out, err = run(["docker", "ps", "-a", "--format",
                        '{{.Names}}|{{.Label "com.docker.compose.oneoff"}}'], 60)
    if rc:
        log(f"coverage: docker ps failed: {err.strip()[-200:]}")
        return 8
    here = {ln.split("|")[0] for ln in out.split() if not ln.endswith("|True")}
    images = (conf.get("hosts") or {}).get(host) or {}
    listed = {n for e in images.values() for n in (e["containers"] if isinstance(e, dict) else e)}
    others = cov.get("others") or {}
    try:                                            # "docker run --rm" (a scan, a backup) goes when it ends
        open_ = sorted(n for n in here - listed - set(others) if not passing(inspect(n)))
    except Stop as e:
        log(f"coverage: {e}")
        return 8
    log(f"coverage: {len(here)} containers: {len(here & listed)} on this list, {len(here & set(others) - listed)} updated "
        f"another way or on purpose not at all, {len(open_)} not covered" + (f": {', '.join(open_)}" if open_ else ""))
    gone = sorted(set(others) - here)
    if gone:
        log(f"coverage: named as covered another way, but not here: {', '.join(gone)}")
    return 8 if open_ and cov.get("mode") == "enforce" else 0


# -- going back ---------------------------------------------------------------------------------------------------------
def go_back(job, have, sleep, persist):
    ref = job.ref
    if not have:
        log(f"{ref}: no previous image to go back to")
        return 2
    tag(tagged(ref, "previous"), ref)
    code, there = 1, True
    for n in job.go:
        c, up = inspect(n), True
        if image_id(kept(ref, n)) and (c is None or runs(c) != manifest(kept(ref, n))):
            ok, why = put_back(n, job, sleep, persist)          # it was behind: back to what it ran, not the tag's image
        elif not image_id(kept(ref, n)) and (c is None or behind(c, ref)):
            ok, why = job.up(n)
            if ok:
                ok, why = wait_ok(n, sleep)
        else:                                       # never left its image, though compose may have stopped it
            up, why = start_again(n)
            ok, why = wait_ok(n, sleep, was=job.restarts.get(n, 0)) if up else (False, why)
        log(f"{n}: {'back and ok' if ok else 'STILL FAILING'} on the previous {ref} ({why})")
        code, there = code if ok else 2, there and up and is_back(n, ref)
    settle(job, there, "previous", persist)
    return code


def catch_up(job, sleep, persist):
    """Nothing new tonight. A container an earlier night skipped still runs an older build, so bring it along once it is
    well again; one that fails is said every night, whatever it runs. The build is good once every container passes on it."""
    ref, st = job.ref, job.st
    tried = st.setdefault("behind_failed", {})
    code, all_ok = 0, bool(job.switched)
    for n in job.switched:
        c, (ok, why), late = inspect(n), check_now(n, sleep), False
        if behind(c, ref):
            all_ok, late = False, True
        if not ok:
            log(f"{n}: failing{', still on an older build of ' + ref if late else ''} ({why}): left alone")
            all_ok, code = False, worst([code, 3])
            continue
        if not late:
            continue
        target = manifest(ref)
        if job.cur.get("manifest", target) != target or release_of_image(ref) != job.cur.get("digest"):
            log(f"{n}: {ref} isn't the build the state says, so {n} isn't moved to it")
            code = worst([code, 3])
            continue
        if tried.get(n) == target:
            log(f"{n}: stays on an older build of {ref}: it failed on this one before")
            code = worst([code, 3])
            continue
        backup = None
        if job.db and release_of(c) != job.cur.get("digest"):
            # another release, on this database: only as a new release gets it
            if job.cur.get("digest") in st["failed_releases"]:
                log(f"{n}: not moved to {ref}: that release failed before")
                code = worst([code, 3])
                continue
            backup = ready_for_release(job)
            if not backup:
                code = worst([code, 3])
                continue
        keep_image(n, ref)
        tag(ref, tagged(ref, "moving"))             # what the tag means, for a run cut off here
        st["pending"] = {"back": "moving", "at": time.strftime("%F"), "name": n, "backup": backup, "record": job.cur,
                         "ran": [n]}
        persist()
        with autoheal_held([n] if backup else []) as held:
            ok, why = job.up(n)
            if ok:
                ok, why = wait_ok(n, sleep, patient=max(job.wait, 1) if backup else 0)
            held.stay = started = bool(not ok and backup and (n in job.made(job.cur) or n in job.missing_now()))
        log(f"{n}: {'caught up and ok' if ok else 'FAILED'} on {ref} ({why})")
        if started:
            return hold([job], {ref: job.cur}, n, persist)
        if ok:
            st.pop("pending")
            tried.pop(n, None)
            persist()
            run(["docker", "rmi", kept(ref, n)], 60)
            run(["docker", "rmi", tagged(ref, "moving")], 60)
            continue
        c = inspect(n)
        if c is not None and not behind(c, ref) and network_ok(job.upstream):       # it was made on it, and failed there
            tried[n] = target
        st["pending"] = {"back": "moving", "at": time.strftime("%F"), "name": n, "ran": [n]}     # from here on it goes back
        persist()
        up = True
        if is_back(n, ref):                         # it never left its image, though compose may have stopped it
            up, why = start_again(n)
            ok, why = wait_ok(n, sleep, was=job.restarts.get(n, 0)) if up else (False, why)
        else:
            ok, why = put_back(n, job, sleep, persist)
        log(f"{n}: {'back and ok' if ok else 'STILL FAILING'} on its older build ({why})")
        code = worst([code, 1 if ok else 2])
        there = up and is_back(n, ref)
        settle(job, there, "moving", persist)
        if not there:
            return code
    if all_ok and st.get("current"):
        st["good"] = st["current"]
    persist()
    return code


def waited(ref, waiting, mode, code):
    """A listed container still on the upstream image fails the nightly run (4), so a half-done switch can't hide."""
    if waiting and mode == "run":
        log(f"{ref}: not on it yet: {', '.join(waiting)} (switch its compose image to {ref})")
        return code or 4
    return code


def rehearse(name, state=None, sleep=time.sleep, persist=lambda: None):
    c = inspect(name)
    ref = (c or {}).get("Config", {}).get("Image", "")
    if not ref.startswith("patched/"):
        log(f"{name}: not on a patched/ image, nothing to rehearse")
        return 3
    st = (state if state is not None else {}).setdefault(ref, {})
    if st.get("pending"):
        log(f"{name}: a run was cut off while changing {ref}: the nightly run puts that right first")
        return 3
    if behind(c, ref):
        log(f"{name}: runs an older build than {ref}: not rehearsed, since going back would change it")
        return 3
    if st.get("held") or not (c.get("State") or {}).get("Running"):
        log(f"{name}: {'left alone on a release that failed' if st.get('held') else 'not running'}: not rehearsed")
        return 3
    run(["docker", "rmi", kept(ref, name)], 60)     # it runs the tag's image, so one kept is stale: never to go back to
    base = tagged(ref, "rehearse-base")
    tag(ref, base)                                  # BuildKit's FROM takes a name, not an image ID
    st["pending"] = {"back": "rehearse-base", "at": time.strftime("%F"), "name": name, "ran": [name]}
    persist()
    tmp = tempfile.mkdtemp(prefix="image-patch-rehearse.")
    try:
        with open(os.path.join(tmp, "Dockerfile"), "w", encoding="utf-8") as f:
            f.write(REHEARSAL.format(image=base))
        rc, _, err = run(["docker", "build", "-q", "-t", ref, tmp], 300)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if rc:
        tag(base, ref)
        run(["docker", "rmi", base], 60)
        st.pop("pending")
        persist()
        log(f"{name}: rehearsal image didn't build: {err.strip()[-200:]}")
        return 3
    compose_up(name)
    ok, why = wait_ok(name, sleep)
    log(f"rehearsal: {name} on a broken image: {'PASSED THE CHECKS (the checks are wrong)' if ok else 'failed, as it must'} ({why})")
    tag(base, ref)
    compose_up(name)
    back, why2 = wait_ok(name, sleep)
    log(f"rehearsal: {name} back on its image: {'ok' if back else 'STILL FAILING'} ({why2})")
    if is_back(name, ref):                          # until then the nightly run goes on going back
        st.pop("pending")
        persist()
        run(["docker", "rmi", base], 60)
    return 0 if (not ok and back) else 2


def busy(locks=("/var/lib/dpkg/lock-frontend", "/var/lib/dpkg/lock")):
    """Whether an install holds dpkg's lock, asked the way apt asks: take it for a moment (a POSIX lock) and let go.
    Not process names: unattended-upgrades' shutdown helper runs all day as unattended-upgr (the first live
    run waited on it); not fuser, which not every host has."""
    import fcntl
    held = []
    for path in locks:
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        try:
            fcntl.lockf(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.lockf(fd, fcntl.LOCK_UN)
        except OSError:
            held.append(path)
        finally:
            os.close(fd)
    return held



def calendar():
    return f"*-*-* {TIMER}:00" + (" " + TIMEZONE if TIMEZONE else "")


def timer_unit():
    return f"""[Unit]
Description=Nightly container updates (image-patch), {TIMER} {TIMEZONE or "local time"}

[Timer]
OnCalendar={calendar()}
Persistent=false

[Install]
WantedBy=timers.target
"""


def install(host, config=None):
    """This file, the list (config, or the one installed before, or on a first install the image_patch.json beside this
    file), the timer. Nothing is replaced until the list and the time are known to be good."""
    source = config or (CONF if os.path.exists(CONF) else os.path.join(HERE, "image_patch.json"))
    try:
        use_settings(load(source), host)
    except (OSError, ValueError) as e:
        print(f"not installed: {source}: {type(e).__name__}: {e}")
        return 3
    if run(["systemd-analyze", "calendar", calendar()], 60)[0]:
        print(f"not installed: {source}: systemd doesn't know the time {calendar()!r}")
        return 3
    os.umask(0o022)
    os.makedirs(os.path.dirname(CONF), exist_ok=True)
    if os.path.abspath(source) != CONF:
        with open(source, "rb") as a, open(CONF + ".new", "wb", opener=lambda p, f: os.open(p, f, 0o600)) as b:
            b.write(a.read())
        os.replace(CONF + ".new", CONF)
    os.chmod(CONF, 0o600)                           # root's alone: a probe can hold a login
    # The program after its list, and in one step: cut off in between, the old one still runs, never a new one on an old
    # list (another label, and it wouldn't know its own images) or half a file.
    if os.path.abspath(__file__) != PROGRAM:
        shutil.copy(os.path.abspath(__file__), PROGRAM + ".new")
        os.chmod(PROGRAM + ".new", 0o755)
        os.replace(PROGRAM + ".new", PROGRAM)
    os.chmod(PROGRAM, 0o755)
    print(f"list: {CONF}" + ("" if os.path.abspath(source) == CONF else f", from {source}"))
    with open(os.path.join(UNITS, "image-patch.service"), "w") as f:
        f.write("""[Unit]
Description=Update the listed containers, check them, put back what broke
Documentation=""" + DOCS + """
After=docker.service network-online.target
Requires=docker.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=""" + PROGRAM + """
TimeoutStartSec=""" + str(TIME_LIMIT) + """min
""")
    with open(os.path.join(UNITS, "image-patch.timer"), "w") as f:
        f.write(timer_unit())
    for cmd in (["daemon-reload"], ["enable", "image-patch.timer"], ["restart", "image-patch.timer"]):
        rc, _, err = run(["systemctl", *cmd], 60)
        if rc:
            print(f"systemctl {' '.join(cmd)} failed: {err.strip()[-300:]}")
            return 3
    print(run(["systemctl", "list-timers", "image-patch.timer", "--no-legend"], 60)[1].strip())
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--plan", action="store_true")
    g.add_argument("--check", action="store_true")
    g.add_argument("--build-only", nargs="+", metavar="IMAGE")
    g.add_argument("--seed", action="store_true")
    g.add_argument("--rehearse", metavar="NAME")
    g.add_argument("--backup", metavar="IMAGE")
    g.add_argument("--coverage", action="store_true")
    g.add_argument("--install", action="store_true")
    ap.add_argument("--host", default=socket.gethostname().split(".")[0])
    ap.add_argument("--config", default=None)
    a = ap.parse_args(argv)
    if a.install:
        return install(a.host, a.config)
    try:
        conf = load(a.config or (CONF if os.path.exists(CONF) else os.path.join(HERE, "image_patch.json")))
        use_settings(conf, a.host)
        state = load(STATE, {})
    except (OSError, ValueError) as e:
        log(f"not run: the list or the state can't be read: {type(e).__name__}: {e}")
        return 3
    images = (conf.get("hosts") or {}).get(a.host) or {}
    if a.coverage:
        return coverage(conf, a.host)
    if not images and a.host not in (conf.get("coverage") or {}):
        log(f"not run: {a.host} isn't on the list")
        return 3
    PROBES.clear()
    for entry in images.values():
        PROBES.update(entry.get("probes", {}) if isinstance(entry, dict) else {})
    named = a.build_only or ([a.backup] if a.backup else [])
    if named:
        unknown = [i for i in named if i not in images]
        if unknown:
            log(f"not on {a.host}'s list: {', '.join(unknown)}")
            return 3
        images = {i: images[i] for i in named}
    mode = "plan" if a.plan else "check" if a.check else "build" if a.build_only else "run"
    global ENDS
    ENDS = time.monotonic() + TIME_LIMIT * 60       # systemd counts from here too, the wait for dpkg included
    import fcntl                                # here, so the tests import this on Windows
    lockf = open(LOCK, "w")
    try:
        fcntl.flock(lockf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another run is going: not run")
        return 5
    state = load(STATE, {})                     # again, now that no other run can be writing it

    def persist():
        save(STATE, state)
    if a.backup:
        job = Job(a.backup, images[a.backup], state)
        job.look()
        if not job.db:
            log(f"{job.ref}: no database in its entry")
            return 3
        return 0 if back_up(job) else 3
    if a.seed:
        return seed(images)
    if a.rehearse:
        return rehearse(a.rehearse, state, persist=persist)
    if mode in ("run", "build"):
        for _ in range(180):                    # up to 30 minutes
            b = busy()
            if not b:
                break
            time.sleep(10)
        else:
            log(f"dpkg still locked ({', '.join(b)}) after 30 minutes: not run")
            return 5
    day = time.strftime("%F")
    codes = []
    pull_retries = {"left": PULL_RETRIES}
    for members in groups(images):
        try:
            codes.append(patch_group([Job(up, entry, state) for up, entry in members], mode, day,
                                     pull_retries=pull_retries,
                                     persist=persist if mode in ("run", "build") else lambda: None))
        except Exception as e:                  # one image's surprise never stops the rest
            log(f"{', '.join(patched_ref(up) for up, _ in members)}: {type(e).__name__}: {e}")
            codes.append(3)
        if mode in ("run", "build"):            # after each image: a run cut off later keeps what it did
            persist()
    if mode in ("run", "build"):
        tidy()
    if mode in ("run", "plan"):
        codes.append(coverage(conf, a.host))
    return worst(codes)


def seed(images):
    """Compose never pulls a patched/ image, so a host without them could start nothing on the list. An app that is here
    already is --build-only's: the newest release under its name would be an update at compose's next start, with no
    backup, no check and no way back."""
    code = 0
    for up, entry in images.items():
        job = Job(up, entry, {})
        ref = job.ref
        if image_id(ref):
            continue
        here = [n for n in job.names if inspect(n)]
        if here:
            log(f"{ref}: {', '.join(here)} here already: image-patch --build-only {up} makes it")
            continue
        if not room([job]):
            code = 3
            continue
        rc, _, err = run(["docker", "pull", "-q", up], 1800)
        if rc:
            log(f"{ref}: not pulled: {err.strip()[-200:]}")
            code = 6
            continue
        tmp = tempfile.mkdtemp(prefix="image-patch.")           # not a bare tag, for NO_PATHS' sake
        try:
            with open(os.path.join(tmp, "Dockerfile"), "w", encoding="utf-8") as f:
                f.write(f"FROM {up}\nLABEL{NO_PATHS}\n")
            rc, out, err = run(["docker", "build", "-q", "-t", ref, tmp], 300)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if rc:
            log(f"{ref}: not made: {why_failed(err or out)}")
            code = 3
            continue
        log(f"{ref}: {up} as it is, for its first start here"
            + (": its newest release, which changes a database put back from a backup as it starts, so keep that backup"
               if job.db else ""))
    return code


TIDY = (["docker", "image", "prune", "-f"], ["docker", "builder", "prune", "-f", "--filter", "until=168h"],
        ["docker", "builder", "prune", "-f", "--max-used-space", "10gb"])


def tidy():
    """What the nightly pulls and builds leave behind: images no tag names any more (an upstream whose tag moved, this
    script's own replaced builds), build cache over a week old, and then the least recently used until 10 GB is left
    (nightly rebuilds touch most of the cache, so little in it is ever a week old). Cache that images share isn't counted
    and wouldn't free anything. Only with the setting "prune", since it takes the untagged images and build cache of
    everything on the host, not just this job's. A dangling prune leaves every tag, the -previous rollbacks too, and every image a
    container uses. A failure is logged and changes nothing else: the disk alert is the backstop."""
    for cmd in TIDY if PRUNE else ():
        rc, out, err = run(cmd, 600)
        what = " ".join(c for c in cmd[1:] if c != "-f")
        if rc:
            log(f"{what} failed: {(err or out).strip()[:200]}")
            continue
        total = [ln.split(":", 1)[1].strip() for ln in out.splitlines() if ln.startswith("Total")]
        log(f"{what}: freed {total[-1] if total else '0B'}")


if __name__ == "__main__":
    sys.exit(main())
