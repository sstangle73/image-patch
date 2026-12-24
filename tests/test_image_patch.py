#!/usr/bin/env python3
"""image_patch.py on a Docker made of Python: python -m unittest discover tests

A fake docker in memory holds the tags, the images (each with its user, package list and whether it crashes), the
containers and an upstream registry, and builds an image from the Dockerfile the script writes, with the packages its
fake distribution has that night. What matters: a broken image never stays, nothing restarts when nothing changed, a
build that failed isn't tried again, a container still on its upstream image fails the run, and the rollback rehearsal
proves the checks. Made-up values only.
"""
import contextlib
import hashlib
import importlib.metadata
import io
import json
import os
import pathlib
import re
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import unittest.mock as mock

HERE = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))
import image_patch as ip  # noqa: E402

UP = "example/web:stable-alpine"
REF = "patched/" + UP
DAY = "2026-11-21"


def h(*parts):
    return "sha256:" + hashlib.sha256("|".join(parts).encode()).hexdigest()


class FakeDocker:
    def __init__(self):
        self.tags = {}            # ref -> image id
        self.images = {}          # id -> {user, pkgs, pm, crashes, repodigests}
        self.registry = {}        # upstream ref -> (digest, id)
        self.published = {}       # every digest a publisher ever had -> id
        self.removed = {}
        self.containers = {}      # name -> {ref, id, restarts, health, labels, started}
        self.repo_pkgs = "musl-1.2.5-r1\nbrotli-libs-1.2.1-r0\n"   # what the distribution has tonight
        self.pull_fails = self.build_fails = False
        self.broken = []                 # [((words), (rc, out, err))]
        self.cut_at_compose = False      # the run is killed right after a container is recreated
        self.calls = []

    # -- set up
    def upstream(self, ref=UP, version="1", user="101", pm="apk", own="musl-1.2.5-r0\n", crashes=False):
        """own: the packages the publisher's image has as it is (a fix behind the distribution's, by default)."""
        iid = h("up", ref, version)
        digest = h("digest", ref, version)
        repo = ref.rpartition(":")[0].removeprefix("docker.io/")            # as Docker records it
        self.registry[ref] = (f"{repo}@{digest}", iid)
        self.published[f"{repo}@{digest}"] = iid
        self.images.setdefault(iid, {"user": user, "pkgs": "", "pm": pm, "crashes": crashes, "repodigests": [],
                                     "own": own})
        return iid

    def container(self, name, ref=REF, health="healthy", service=None):
        self.containers[name] = {"ref": ref, "id": self.tags.get(ref), "restarts": 0, "health": health,
                                 # a publisher's image: its ID is its digest
                                 "digest": self.registry[ref][0].split("@")[1] if ref in self.registry else None,
                                 "running": True, "started": "2026-11-20T08:00:00Z",
                                 "labels": {"com.docker.compose.project.working_dir": f"/srv/{name}",
                                            "com.docker.compose.project.config_files": f"/srv/{name}/compose.yaml",
                                            "com.docker.compose.project": name,
                                            "com.docker.compose.service": service or "web"}}

    def state_of(self, name):
        c = self.containers[name]
        img = self.images.get(c["id"], {})
        return img

    # -- the fake command
    def __call__(self, cmd, timeout=900, cwd=None):
        self.calls.append(cmd)
        for match, answer in self.broken:           # a test's own failures, by the command's words
            if all(w in " ".join(cmd) for w in match):
                return answer
        assert cmd[0] == "docker", cmd
        a = cmd[1:]
        if a[0] == "version":
            return 0, "29.10.2\n", ""
        if a[:2] == ["image", "inspect"]:
            fmt, ref = a[-2], a[-1]
            iid = self.resolve(ref)
            if not iid:
                return 1, "", "No such image"
            img = self.images[iid]
            if fmt == "{{.Descriptor.Digest}}":
                assert a[2] == "--platform", a
                return 0, self.images[iid].get("manifest", iid) + "\n", ""
            if fmt == "{{.Size}}":
                return 0, str(img.get("size", 100_000_000)) + "\n", ""
            if fmt == "{{.Id}}":
                return 0, iid + "\n", ""
            if fmt == "user={{.Config.User}}":
                return 0, f"user={img['user']}\n", ""
            if fmt.startswith("{{index .Config.Labels"):
                return 0, img.get("labels", {}).get(fmt.split('"')[1], "") + "\n", ""
            if "RepoDigests" in fmt:
                return 0, "".join(d + "\n" for d in img["repodigests"]), ""
        if a[0] == "inspect":
            c = self.containers.get(a[1])
            if not c:
                return 1, "[]", "No such object"
            crashes = self.images.get(c["id"], {}).get("crashes")
            st = {"Running": c["running"] and not crashes, "Restarting": False, "Status": c.get("status") or ("running" if c["running"] and not crashes else "exited"),
                  "ExitCode": 3 if crashes else 0, "StartedAt": c["started"], "FinishedAt": c.get("finished", "")}
            if c["health"] and not crashes:
                st["Health"] = {"Status": c["health"]}
            return 0, json.dumps([{"State": st, "RestartCount": c["restarts"], "Image": c.get("digest") or c["id"],
                                   "ImageManifestDescriptor": {"digest": self.images.get(c["id"], {}).get("manifest", c["id"])},
                                   "Config": dict({"Image": c["ref"], "Labels": dict(
                                       c["labels"], **self.images.get(c["id"], {}).get("labels", {}))}, **c.get("config", {}))}]), ""
        if a[0] == "pull":
            if type(self.pull_fails) is int and self.pull_fails:   # fails this many more times, then pulls
                self.pull_fails -= 1
                return 1, "", "Error response from daemon: Get \"https://ghcr.io/v2/\": net/http: TLS handshake timeout"
            if not self.pull_fails and a[-1] in self.published:       # by digest: an older release, still there
                self.images[self.published[a[-1]]]["repodigests"] = [a[-1]]
                return 0, "", ""
            if self.pull_fails or a[2] not in self.registry:
                return 1, "", "pull failed"
            rd, iid = self.registry[a[2]]
            self.tags[a[2]] = iid
            for img in self.images.values():              # the tag moves off the image that had it, which is pruned
                if img["repodigests"] and img["repodigests"][0].split("@")[0] == rd.split("@")[0]:
                    img["repodigests"] = []
            self.images[iid]["repodigests"] = [rd]
            return 0, "", ""
        if a[0] == "run":
            ref, prog = a[a.index("--entrypoint") + 2], a[a.index("--entrypoint") + 1]
            img = self.images[self.resolve(ref)]
            if prog == "sh" and "command -v" in a[-1]:
                return 0, {"apk": "/sbin/apk\n", "apt": "/usr/bin/apt-get\n"}.get(img["pm"], ""), ""
            if prog == "sh":                              # the package list, as the image has it
                assert a[-1].startswith(ip.PKG_LIST[img["pm"]]) and a[a.index("--user") + 1] == "0", a
                py = "/venv/bin/python" in a[-1] and img.get("py")
                return 0, (img.get("own") or img["pkgs"]) + (f"brotli=={py}\n" if py else ""), ""
            if prog == "cat":
                return (0, img["pkgs"], "") if img["pkgs"] else (1, "", "No such file")
        if a[0] == "build":
            return self.build(a, cwd)
        if a[0] == "tag":
            iid = self.resolve(a[1])
            if not iid:
                return 1, "", "No such image"
            self.tags[a[2]] = iid
            return 0, "", ""
        if a[0] == "rmi":
            self.tags.pop(a[1], None)
            return 0, "", ""
        if a[:2] == ["image", "prune"]:
            return 0, "Deleted Images:\nuntagged: x\n\nTotal reclaimed space: 7.098GB\n", ""
        if a[:2] == ["builder", "prune"]:
            return 0, "ID\tRECLAIMABLE\tSIZE\nabc\ttrue\t1GB\nTotal:\t7.783GB\n", ""
        if a[0] == "ps" and "status=created" in a:
            return 0, "".join(f"{n}\n" for n, c in self.containers.items() if c.get("status") == "created"), ""
        if a[0] == "rm":
            del self.containers[a[1]]
            return 0, a[1], ""
        if a[0] == "ps":
            return 0, "".join(f"{n}|{'True' if n.startswith('one-off') else ''}\n" for n in self.containers), ""
        if a[0] == "start":
            self.containers[a[1]].update(running=True, status=None, started="2026-11-21T08:50:00Z")
            return 0, a[1], ""
        if a[0] == "compose" and "--no-start" in a:
            c = self.again(a[a.index("-p") + 1])
            c.update(id=self.tags.get(c["ref"]), running=False, started="0001-01-01T00:00:00Z")
            return 0, "created", ""
        if a[0] == "compose":
            name = a[a.index("-p") + 1]
            c = self.again(name)
            c["id"] = self.tags.get(c["ref"])
            if self.cut_at_compose:
                raise KeyboardInterrupt
            c["restarts"], c["started"], c["running"] = 0, "2026-11-21T08:50:00Z", True
            return 0, "recreated", ""
        raise AssertionError(f"unexpected {cmd}")

    def remove(self, name):
        """docker rm, or compose between taking the old one away and making the new."""
        self.removed[name] = self.containers.pop(name)

    def again(self, name):
        if name not in self.containers:
            self.containers[name] = self.removed.pop(name)
        return self.containers[name]

    def resolve(self, ref):
        if ref in self.images:
            return ref
        if ref in self.tags:
            return self.tags[ref]
        return next((iid for iid, img in self.images.items() if ref in img["repodigests"]), None)

    def build(self, a, _cwd):
        if self.build_fails:
            if type(self.build_fails) is int:         # fails this many more times, then builds
                self.build_fails -= 1
            return 1, "", "------\n 1.20 E: Failed to fetch http://x/pool/a.deb  404  Not Found\n------\nERROR: failed to build"
        tag, ctx = a[a.index("-t") + 1], a[-1]
        text = pathlib.Path(ctx, "Dockerfile").read_text(encoding="utf-8")
        self.last_dockerfile = text
        base = re.search(r"^FROM (\S+)", text, re.M).group(1)
        parent = self.images[self.resolve(base)]
        if "exit 3" in text:                              # the rehearsal's broken copy
            iid = h("broken", base)
            self.images[iid] = dict(parent, crashes=True)
        elif "RUN " not in text:                          # the upstream image as it is: labels only
            iid = h("plain", base)
            self.images.setdefault(iid, dict(parent, repodigests=[], plain=True))
        else:
            pkgs = self.repo_pkgs if parent["pm"] == "apk" else "libc6=2.41\n"
            want = re.search(r" raise brotli==([\d.]+)", text)
            if want and parent.get("py"):             # raised if older; listed either way
                pkgs += f"brotli=={max(want.group(1), parent['py'])}\n"
            iid = h("patched", base, pkgs)
            self.images.setdefault(iid, dict(parent, pkgs=pkgs, repodigests=[]))
        self.images[iid] = dict(self.images[iid], labels=dict(re.findall(r'(io[.\w-]+)="([^"]*)"', text)) or parent.get("labels", {}))
        self.tags[tag] = iid
        return 0, iid, ""


def patient_rename(src, dst, real=os.rename):
    """Windows' virus scanner holds a file just written, and its folder can't be renamed for that moment."""
    for _ in range(50):
        try:
            return real(src, dst)
        except PermissionError:
            time.sleep(0.05)
    return real(src, dst)


class Case(unittest.TestCase):
    def setUp(self):
        self.d = FakeDocker()
        self.d.upstream()
        tmp = tempfile.mkdtemp(prefix="ip-test.")
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        self.network = mock.Mock(return_value=True)
        self.saved = []
        self.free = 100e9
        self.tmp = pathlib.Path(tmp)
        for p in (mock.patch.object(ip.shutil, "disk_usage", lambda d: types.SimpleNamespace(free=self.free)),
                  mock.patch.object(ip, "HOLD", os.path.join(tmp, "hold")),
                  mock.patch.object(ip, "ASK_WAITS", (0, 0)), mock.patch.object(ip.os, "rename", patient_rename),
                  mock.patch.object(ip, "AUTOHEAL", os.path.join(tmp, "autoheal")),
                  mock.patch.object(ip, "BACKUPS", os.path.join(tmp, "backups")),
                  mock.patch.dict(ip.PROBES, clear=True), mock.patch.object(ip, "run", self.d), mock.patch.object(ip, "network_ok", self.network), mock.patch.object(ip, "LOG", os.path.join(tmp, "log")),
                  mock.patch.object(ip, "STATE", os.path.join(tmp, "state.json")),
                  mock.patch.object(ip, "LOCK", os.path.join(tmp, "lock"))):
            p.start()
            self.addCleanup(p.stop)
        self.state = {}
        self.out = []
        p = mock.patch.object(ip, "log", self.out.append)
        p.start()
        self.addCleanup(p.stop)

    def night(self, names=("web1",), mode="run", upstream=UP):
        return ip.patch(upstream, list(names), self.state, mode, DAY, sleep=lambda s: None,
                        persist=lambda: self.saved.append(json.loads(json.dumps(self.state))))

    def first(self, names=("web1",)):
        """A night where the image is built and the containers are switched to it, as the rollout leaves them."""
        self.assertEqual(self.night(names, mode="build"), 0)
        for n in names:
            self.d.container(n)
        return self.d.tags[REF]

    def ups(self):
        return [c for c in self.d.calls if c[:2] == ["docker", "compose"]]


class Builds(Case):
    def test_dockerfile_upgrades_and_puts_the_user_back(self):
        self.first()
        df = self.d.last_dockerfile
        self.assertIn("FROM example/web@sha256:", df)
        self.assertIn("USER root\n", df)
        self.assertIn("apk upgrade --no-cache", df)
        self.assertIn("ARG PATCH_DAY", df)
        self.assertTrue(df.rstrip().splitlines()[-2] == "USER 101", df)
        self.assertIn('io.image-patch.upstream="example/web:stable-alpine"', df)

    def test_a_failed_look_at_the_user_never_builds_a_root_image(self):
        self.first()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.d.broken = [(("user=",), (1, "", "timeout"))]
        with self.assertRaises(ip.Stop):
            self.night()
        self.assertEqual(self.ups(), [])

    def test_apt_image_with_no_user_stays_root(self):
        up = "example/agent:2"
        self.d.upstream(up, user="", pm="apt")
        self.assertEqual(self.night(mode="build", upstream=up), 0)
        df = self.d.last_dockerfile
        self.assertIn("-o Acquire::Retries=3 -o Acquire::http::Timeout=60 -o Dpkg::Options::=--force-confold upgrade", df)
        self.assertIn("dpkg-query -W -f='${Package}=${Version}\\n'", df)
        self.assertEqual(df.count("USER "), 1)

    def test_no_package_manager_cant_be_patched(self):
        up = "example/distroless:1"
        self.d.upstream(up, pm=None)
        self.assertEqual(self.night(mode="build", upstream=up), 3)
        self.assertNotIn("patched/" + up, self.d.tags)

    def test_failed_build_leaves_everything(self):
        old = self.first()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.d.build_fails = True
        self.assertEqual(self.night(), 3)
        self.assertEqual(self.d.tags[REF], old)
        self.assertEqual(self.ups(), [])

    def test_a_build_that_fails_once_is_tried_again_and_says_why(self):
        self.first()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.d.build_fails = 1
        self.assertEqual(self.night(), 0)
        self.assertEqual(len(self.ups()), 1)
        self.assertTrue(any("E: Failed to fetch" in o and "once more" in o for o in self.out), self.out)

    def test_pull_failure_builds_from_the_image_here_and_says_so(self):
        self.first()
        self.d.pull_fails = True
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 6)
        self.assertEqual(self.d.containers["web1"]["id"], self.d.tags[REF])
        self.assertEqual(len(self.ups()), 1)
        self.assertTrue(any("pull of " + UP + " failed again: pull failed" in o for o in self.out), self.out)

    def test_the_runs_pull_retries_run_out(self):
        """A registry down all night: the retries are the run's, not one per image."""
        self.first()
        self.d.pull_fails = True
        budget, slept = {"left": 1}, []
        for _ in range(2):
            ip.patch(UP, ["web1"], self.state, "run", DAY, sleep=slept.append, pull_retries=budget)
        self.assertEqual((budget["left"], slept), (0, [ip.BUILD_RETRY_WAIT]))
        self.assertTrue(any("retries are used up" in o for o in self.out), self.out)

    def test_a_pull_that_fails_once_is_tried_again_and_named(self):
        self.first()
        self.d.pull_fails = 1
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 0)
        self.assertEqual(sum(1 for c in self.d.calls if c[1] == "pull"), 3)   # first(), then the failure and the retry
        self.assertTrue(any("pull of " + UP + " failed, once more" in o and "TLS handshake timeout" in o
                            for o in self.out), self.out)


class PythonPackages(Case):
    """An app's own Python packages, which the distribution's upgrade can't reach: raised when older, else untouched."""

    CURRENT = "musl-1.2.5-r1\nbrotli-libs-1.2.1-r0\n"     # FakeDocker's distribution tonight
    ENTRY = {"containers": ["web1"], "python": {"interpreter": "/venv/bin/python", "packages": {"brotli": "1.2.1"}}}

    def app(self, version, py):
        self.d.images[self.d.upstream(version=version, own=self.CURRENT)]["py"] = py

    def go(self, entry=None, mode="run"):
        return ip.patch(UP, entry or self.ENTRY, self.state, mode, DAY, sleep=lambda s: None)

    def running(self):
        return self.d.images[self.d.containers["web1"]["id"]]

    def test_an_old_one_is_raised_on_an_image_already_patched(self):
        self.app("0", "1.2.0")
        self.first()                                    # the list doesn't name it yet: nothing for the layer to do
        self.assertTrue(self.running().get("plain"))
        self.assertEqual(self.go(), 0)
        self.assertFalse(self.running().get("plain"))
        self.assertIn("brotli==1.2.1\n", self.running()["pkgs"])
        n = len(self.ups())
        self.assertEqual((self.go(), len(self.ups())), (0, n))      # and the next night restarts nothing

    def test_a_release_with_its_own_fix_runs_as_it_is(self):
        self.app("0", "1.2.0")
        self.first()
        self.go()
        for version, py in (("2", "1.2.1"), ("3", "1.3.0"), ("4", None)):     # as new, newer, and gone from the image
            with self.subTest(py=py):
                self.app(version, py)
                self.assertEqual(self.go(), 0)
                self.assertTrue(self.running().get("plain"))

    def test_without_the_key_nothing_about_the_build_changes(self):
        self.first()
        self.assertEqual(self.d.last_dockerfile.count("RUN "), 1)
        self.assertNotIn("pip", self.d.last_dockerfile)

    def test_the_dockerfile_step_is_one_line_and_keeps_the_images_user(self):
        self.app("0", "1.2.0")
        self.first()
        self.go()
        runs = [ln for ln in self.d.last_dockerfile.splitlines() if ln.startswith("RUN ")]
        self.assertEqual(len(runs), 2)
        shell, c, command = json.loads(runs[1][4:])
        self.assertEqual((shell, c), ("/bin/sh", "-c"))
        self.assertTrue(command.endswith(f") >> {ip.PKGS}"), command)
        self.assertLess(self.d.last_dockerfile.index(runs[1]), self.d.last_dockerfile.index("USER 101"))

    def test_a_look_that_fails_isnt_taken_for_nothing_to_do(self):
        self.app("0", "1.2.0")
        self.first()
        self.d.broken = [(("--user", " list brotli=="), (1, "musl-1.2.5-r1\n", "brotli: its version can't be read"))]
        self.assertEqual(self.go(), 3)
        self.assertEqual(self.ups(), [])

    def code(self, installed, what="raise", after="1.2.1"):
        """PYTHON_CODE itself, with a made-up package and pip: (its exit, what it printed, pip's command or None)"""
        now, ran, out = [installed], [], io.StringIO()

        def version(name):
            if now[0] == "absent":
                raise importlib.metadata.PackageNotFoundError(name)
            return now[0]

        def pip(cmd, **kw):
            ran.append((cmd, kw))
            now[0] = after

        with mock.patch("importlib.metadata.version", version), mock.patch("subprocess.run", pip), \
                mock.patch.object(sys, "argv", ["-c", what, "brotli==1.2.1"]), contextlib.redirect_stdout(out):
            try:
                exec(compile(ip.PYTHON_CODE, "code", "exec"), {})
                rc = 0
            except SystemExit as e:
                rc = e.code
        return rc, out.getvalue(), ran[0] if ran else None

    def test_only_an_older_one_is_raised(self):
        for old in ("1.2.0", "1.1", "1.2.1rc1", "1.2.1.dev3", "0.9.9"):
            with self.subTest(old):
                rc, out, ran = self.code(old)
                self.assertEqual((rc, out), (0, "brotli==1.2.1\n"))
                self.assertEqual(ran[0][-1], "brotli==1.2.1")
                self.assertLessEqual({"--isolated", "--no-deps", "--only-binary", "https://pypi.org/simple"}, set(ran[0]))
                self.assertEqual((ran[1]["env"]["PIP_CONFIG_FILE"], ran[1]["check"]), (os.devnull, True))
        for new in ("1.2.1", "1.2.1.0", "1.2.1.post1", "1.2.1+local", "1.2.10", "1.10", "2"):
            with self.subTest(new):
                self.assertEqual(self.code(new), (0, f"brotli=={new}\n", None))
        self.assertEqual(self.code("absent"), (0, "brotli absent\n", None))
        self.assertEqual(self.code("1.2.0", "list"), (0, "brotli==1.2.0\n", None))

    def test_what_it_cant_read_or_raise_stops_it(self):
        self.assertIn("can't be read", self.code(None)[0])
        self.assertIn("not a version", self.code("1!1.0")[0])
        self.assertIn("after raising it", self.code("1.2.0", after="1.2.0")[0])      # pip said fine, and did nothing

    def test_a_bad_entry_is_refused(self):
        good = {"interpreter": "/venv/bin/python", "packages": {"brotli": "1.2.1"}}
        for bad in ({}, {"interpreter": "/venv/bin/python"}, dict(good, packages={}), dict(good, interpreter="python"), dict(good, interpreter="/a b/python"),
                    dict(good, interpreter="/python; id"), dict(good, packages={"brotli": "1.2.1'; id"}), dict(good, extra=1),
                    dict(good, packages={"brotli\nRUN id": "1"}), dict(good, packages={"brotli": ">=1"}), dict(good, packages={"brotli": "1.2.1rc1"}),
                    dict(good, packages=["brotli"]), dict(good, packages={"brotli": "1.2.1\n"})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ip.Job(UP, dict(self.ENTRY, python=bad), {})
        with self.assertRaises(ValueError):             # the publisher only, and a layer: one or the other
            ip.Job(UP, dict(self.ENTRY, layer=False), {})


class TheReturn(Case):
    """A patched image goes back to its publisher's once they catch up: when the upgrade changes nothing, patched/ is the
    publisher's own image with labels only, and the layer comes back only when the distribution has a fix their build
    lacks."""

    CURRENT = "musl-1.2.5-r1\nbrotli-libs-1.2.1-r0\n"     # FakeDocker's distribution tonight

    def caught_up(self, version="2"):
        self.d.upstream(version=version, own=self.CURRENT)

    def test_an_upstream_with_every_fix_runs_as_it_is(self):
        self.d.upstream(version="0", own=self.CURRENT)          # replaces setUp's in the registry
        img = self.d.images[self.first()]
        self.assertTrue(img.get("plain"), img)
        df = self.d.last_dockerfile
        self.assertNotIn("RUN ", df)
        self.assertNotIn("USER ", df)
        self.assertIn('io.image-patch.digest="sha256:', df)         # the security watch reads it
        self.assertIn('io.image-patch.plain="1"', df)
        self.assertTrue(self.state[REF]["current"]["plain"])
        self.assertTrue(any("already has every apk fix" in m for m in self.out), self.out)

    def test_once_the_project_has_the_fixes_the_container_goes_back_to_its_image(self):
        old = self.first()
        self.assertFalse(self.d.images[old].get("plain"))
        self.caught_up()
        self.assertEqual(self.night(), 0)
        now = self.d.images[self.d.containers["web1"]["id"]]
        self.assertTrue(now.get("plain"), now)
        self.assertEqual(self.d.tags[ip.tagged(REF, "previous")], old)    # the rollback still has the last build
        self.assertEqual(len(self.ups()), 1)

    def test_the_same_upstream_catching_up_returns_too(self):
        # A build from before the return existed: its digest and packages unchanged, only the layer has become empty.
        self.d.upstream(version="0", own=self.CURRENT)          # replaces setUp's in the registry
        with mock.patch.object(ip, "upstream_fingerprint", lambda *a: "another"):
            old = self.first()
        self.state[REF]["current"].pop("plain")
        self.assertEqual(self.night(), 0)
        self.assertNotEqual(self.d.containers["web1"]["id"], old)
        self.assertTrue(self.d.images[self.d.containers["web1"]["id"]].get("plain"))

    def test_plain_and_nothing_new_restarts_nothing(self):
        self.first()
        self.caught_up()
        self.night()
        n = len(self.ups())
        self.assertEqual(self.night(), 0)
        self.assertEqual(len(self.ups()), n)
        self.assertTrue(any("nothing new" in m for m in self.out))

    def test_a_new_distribution_fix_brings_the_layer_back(self):
        self.first()
        self.caught_up()
        self.night()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 0)
        now = self.d.images[self.d.containers["web1"]["id"]]
        self.assertFalse(now.get("plain"), now)
        self.assertEqual(now["pkgs"], self.d.repo_pkgs)
        self.assertFalse(self.state[REF]["current"]["plain"])

    def test_the_plan_says_which(self):
        self.first()
        self.caught_up()
        self.night()
        self.night(mode="plan")
        self.assertTrue(any("the upstream image as it is" in m for m in self.out), self.out)


class SlowStarters(unittest.TestCase):
    """An app took over 90 s to answer and its image's check gave it no start period. With one set in
    compose, the check after a recreate waits it out, up to 15 minutes, instead of the flat 3."""

    def tries(self, **hc):
        """Durations in seconds, as compose writes them; Docker reports them in nanoseconds."""
        hc = {k: v if k == "Retries" else v * 1_000_000_000 for k, v in hc.items()}
        return ip.check_tries({"Config": {"Healthcheck": hc}})

    def test_no_start_period_is_the_usual_three_minutes(self):
        self.assertEqual(ip.check_tries({"Config": {}}), ip.CHECK_TRIES)
        self.assertEqual(self.tries(Interval=30, Retries=3), ip.CHECK_TRIES)
        self.assertEqual(ip.check_tries(None), ip.CHECK_TRIES)

    def test_a_start_period_and_the_checks_after_it_are_waited_out(self):
        self.assertEqual(self.tries(StartPeriod=300, Interval=30, Retries=3), 42)       # 300 + 4 x 30 s

    def test_a_short_start_period_never_shortens_the_wait(self):
        self.assertEqual(self.tries(StartPeriod=10, Interval=5, Retries=2), ip.CHECK_TRIES)

    def test_a_start_period_past_the_wait_passes_when_it_ran_all_along(self):
        """airnavradar's is an hour: its verdict comes long after the run, so 15 minutes without a restart is enough."""
        def looks(**kw):
            c = {"State": {"Running": True, "Health": {"Status": "starting"}}, "RestartCount": 0,
                 "Config": {"Healthcheck": {"StartPeriod": 3600 * 10**9}}}
            c.update(kw)
            with mock.patch.object(ip, "inspect", return_value=c):
                return ip.wait_ok("adsb", sleep=lambda s: None)[0]
        self.assertTrue(looks())
        self.assertFalse(looks(RestartCount=1))
        self.assertFalse(looks(Config={"Healthcheck": {"StartPeriod": 600 * 10**9}}))

    def test_the_wait_stops_at_fifteen_minutes(self):
        self.assertEqual(self.tries(StartPeriod=3600), ip.MAX_WAIT // ip.CHECK_WAIT)


class Nights(Case):
    def test_nothing_new_restarts_nothing(self):
        self.first()
        self.assertEqual(self.night(), 0)
        self.assertEqual(self.ups(), [])
        self.assertNotIn(ip.tagged(REF, "candidate"), self.d.tags)
        self.assertTrue(any("nothing new" in m for m in self.out))

    def test_new_packages_recreate_and_keep_the_previous(self):
        old = self.first()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 0)
        new = self.d.tags[REF]
        self.assertNotEqual(new, old)
        self.assertEqual(self.d.tags[ip.tagged(REF, "previous")], old)
        self.assertEqual(self.d.containers["web1"]["id"], new)
        self.assertEqual(self.state[REF]["current"]["pkgs"], ip.hashlib.sha256(self.d.repo_pkgs.encode()).hexdigest()[:16])

    def test_new_upstream_recreates(self):
        old = self.first()
        self.d.upstream(version="2")
        self.assertEqual(self.night(), 0)
        self.assertNotEqual(self.d.containers["web1"]["id"], old)

    def test_compose_up_uses_the_containers_own_project(self):
        self.first()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.night()
        cmd = self.ups()[0]
        self.assertEqual(cmd[-7:], ["up", "-d", "--no-deps", "--no-build", "--pull", "never", "web"])
        self.assertIn("/srv/web1/compose.yaml", cmd)

    def test_compose_up_brings_the_projects_own_env_file(self):
        """Without it a database once came back with no login."""
        self.first()
        self.d.containers["web1"]["labels"]["com.docker.compose.project.environment_file"] = "/srv/web1/compose.env"
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.night()
        cmd = self.ups()[0]
        self.assertEqual(cmd[cmd.index("--env-file") + 1], "/srv/web1/compose.env")
        self.assertLess(cmd.index("--env-file"), cmd.index("up"))
        ran = []                                        # gone: from the state, as it was kept before this too
        with mock.patch.object(ip, "inspect", lambda name: None), mock.patch.object(ip, "run", lambda c, *_, **__: ran.append(c) or (0, "", "")):
            for where, had in ((["/a", "/a/c.yaml", "a", "web", "/a/x.env"], True), (["/a", "/a/c.yaml", "a", "web"], False),
                               (["/a", "/a/c.yaml", "a", "web", None], False)):
                self.assertEqual(ip.compose_up("web1", where=where), (True, ""))
                self.assertEqual("--env-file" in ran[-1], had)

    def test_an_image_cant_name_the_compose_files(self):
        """Its labels are its container's too, and root would run compose on a file the container itself wrote."""
        for text in (ip.dockerfile(UP, "x", "apk", "101", "sha256:1"),
                     ip.PLAIN.format(base="x", label=ip.LABEL, upstream=UP, digest="d", no_paths=ip.NO_PATHS)):
            label = next(x for x in text.splitlines() if x.startswith("LABEL"))
            for k in ("working_dir", "config_files", "environment_file"):
                self.assertIn(f'com.docker.compose.project.{k}=""', label)
        c = {"Config": {"Labels": {f"com.docker.compose.{k}": "" for k in ("project.working_dir", "project.config_files")}}}
        with mock.patch.object(ip, "inspect", lambda name: c), mock.patch.object(ip, "run", side_effect=AssertionError):
            self.assertEqual(ip.compose_up("web1"), (False, "not a compose container"))

    def test_an_image_whose_user_is_a_line_of_dockerfile_isnt_built(self):
        self.d.images[self.d.registry[UP][1]]["user"] = "101\nRUN x \\"
        with self.assertRaisesRegex(ip.Stop, "isn't a user"):
            self.d(["docker", "pull", "-q", UP])
            ip.config_user(UP)
        for user in ("", "101", "1000:1000", "node", "www-data:www-data"):
            self.d.images[self.d.registry[UP][1]]["user"] = user
            self.assertEqual(ip.config_user(UP), user)

    def test_broken_image_goes_back_and_isnt_tried_again(self):
        old = self.first()
        self.d.repo_pkgs += "busybox-1.38-r0\n"
        bad = h("patched", self.d.registry[UP][0], self.d.repo_pkgs)
        self.d.images[bad] = dict(self.d.images[old], pkgs=self.d.repo_pkgs, crashes=True)
        self.assertEqual(self.night(), 1)
        self.assertEqual(self.d.tags[REF], old)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(len(self.state[REF]["failed"]), 1)
        n = len(self.ups())
        self.assertEqual(self.night(), 0)                       # the same build again: left alone
        self.assertEqual(len(self.ups()), n)
        self.assertTrue(any("not tried again" in m for m in self.out))
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"                    # a newer one is tried
        self.assertEqual(self.night(), 0)
        self.assertNotEqual(self.d.containers["web1"]["id"], old)

    def test_second_container_failing_rolls_both_back(self):
        old = self.first(("web1", "web2"))
        self.d.repo_pkgs += "busybox-1.38-r0\n"
        real = self.d.__call__

        def flaky(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"] and "web2" in cmd and self.d.tags[REF] != old:
                self.d.containers["web2"]["running"] = False
            elif cmd[:2] == ["docker", "compose"] and "web2" in cmd:
                self.d.containers["web2"]["running"] = True
            return r
        with mock.patch.object(ip, "run", flaky):
            self.assertEqual(self.night(("web1", "web2")), 1)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.d.containers["web2"]["id"], old)

    def test_still_failing_after_rollback_is_2(self):
        self.first()
        self.d.repo_pkgs += "busybox-1.38-r0\n"
        real = self.d.__call__

        def dead(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"]:
                self.d.containers["web1"]["running"] = False
            return r
        with mock.patch.object(ip, "run", dead):
            self.assertEqual(self.night(), 2)

    def test_failing_before_any_change_is_left_alone(self):
        old = self.first()
        self.d.containers["web1"]["health"] = "unhealthy"
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 3)
        self.assertEqual(self.d.tags[REF], old)
        self.assertEqual(self.ups(), [])

    def test_an_old_restart_doesnt_block_the_night(self):
        self.first()
        self.d.containers["web1"]["restarts"] = 2
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 0)

    def test_container_still_on_upstream_fails_the_run_but_is_built(self):
        self.d.container("web1", ref=UP)
        self.assertEqual(self.night(), 4)
        self.assertIn(REF, self.d.tags)
        self.assertEqual(self.ups(), [])
        self.assertEqual(self.night(), 4)                       # and every night after, until it's switched

    def test_build_only_builds_the_release_in_use_not_a_newer_one(self):
        """The switch would otherwise be an update with no backup, no check and no way back."""
        one = self.d.registry[UP][0].split("@")[1]
        self.d.container("web1", ref=UP)
        self.d.upstream(version="2")
        self.assertEqual(self.night(mode="build"), 0)
        self.assertEqual(self.state[REF]["current"]["digest"], one)

    def test_build_only_touches_no_container(self):
        self.d.container("web1", ref=UP)
        self.assertEqual(self.night(mode="build"), 0)
        self.assertEqual(self.ups(), [])

    def test_plan_and_check_change_nothing(self):
        self.first()
        tags, n = dict(self.d.tags), len(self.d.calls)
        self.assertEqual(self.night(mode="plan"), 0)
        self.assertEqual(self.night(mode="check"), 0)
        self.d.containers["web1"]["running"] = False
        self.assertEqual(self.night(mode="check"), 3)
        self.assertEqual(self.d.tags, tags)
        self.assertFalse([c for c in self.d.calls[n:] if c[1] in ("pull", "build", "tag", "rmi", "compose")])


class Faults(Case):
    """Faults the updater itself once had."""

    def bad_release(self, version="2"):
        self.d.upstream(version=version, crashes=True)
        return self.d.registry[UP][0].split("@")[1]

    # 1. --build-only
    def test_build_only_refuses_an_image_a_container_is_already_on(self):
        old = self.first()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        cur = dict(self.state[REF]["current"])
        self.assertEqual(self.night(mode="build"), 3)
        self.assertEqual((self.d.tags[REF], self.state[REF]["current"]), (old, cur))
        self.assertTrue(any("web1 already on it" in o for o in self.out), self.out)

    # 2. what a failure blocks
    def test_a_failed_release_isnt_brought_back_by_the_next_package_fix(self):
        old = self.first()
        bad = self.bad_release()
        self.assertEqual(self.night(), 1)
        self.assertEqual((self.state[REF]["failed_releases"], self.state[REF]["failed"]), ([bad], []))
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 0)
        cur = self.state[REF]["current"]
        self.assertNotEqual(cur["digest"], bad)
        # the release in use got the fix instead
        self.assertNotEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.d.images[self.d.containers["web1"]["id"]]["pkgs"], self.d.repo_pkgs)
        n = len(self.ups())
        self.assertEqual(self.night(), 0)
        self.assertEqual(len(self.ups()), n)

    def test_the_release_after_a_failed_one_is_taken(self):
        self.first()
        self.bad_release()
        self.night()
        self.d.upstream(version="3")
        self.assertEqual(self.night(), 0)
        self.assertEqual(self.state[REF]["current"]["digest"], h("digest", UP, "3"))
        self.assertEqual(self.state[REF]["good"], self.state[REF]["current"])

    def test_a_failed_package_change_blocks_only_that_build(self):
        old = self.first()
        self.d.repo_pkgs += "busybox-1.38-r0\n"
        bad = h("patched", self.d.registry[UP][0], self.d.repo_pkgs)
        self.d.images[bad] = dict(self.d.images[old], pkgs=self.d.repo_pkgs, crashes=True)
        self.assertEqual(self.night(), 1)
        self.assertEqual(self.state[REF]["failed_releases"], [])
        self.assertEqual(len(self.state[REF]["failed"]), 1)

    def test_a_failure_while_the_network_is_down_blocks_nothing(self):
        old = self.first()
        self.bad_release()
        self.network.return_value = False
        self.assertEqual(self.night(), 1)
        self.assertEqual((self.state[REF]["failed_releases"], self.state[REF]["failed"]), ([], []))
        self.assertEqual(self.d.containers["web1"]["id"], old)

    def test_the_release_in_use_gone_from_the_registry_changes_nothing(self):
        old = self.first()
        self.bad_release()
        self.night()
        self.d.published.clear()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night(), 6)                       # said, or it would go without its fixes unseen
        self.assertEqual(self.d.containers["web1"]["id"], old)

    # 3. a run cut off halfway
    def cut(self, names=("web1",)):
        self.d.cut_at_compose = True
        with self.assertRaises(KeyboardInterrupt):
            self.night(names)
        self.d.cut_at_compose = False
        self.state = self.saved[-1]                       # what the next run finds on disk

    def test_a_cut_off_run_goes_back_first_and_then_tries_again(self):
        old = self.first()
        self.d.upstream(version="2")
        self.cut()
        self.assertNotEqual(self.d.containers["web1"]["id"], old)
        self.assertIn("pending", self.state[REF])
        ids = []
        real = ip.wait_ok
        with mock.patch.object(ip, "wait_ok", lambda n, s, patient=0: ids.append(self.d.containers[n]["id"]) or real(n, s)):
            self.assertEqual(self.night(), 0)
        self.assertEqual(ids[0], old)                     # back on the checked build before the new one is tried
        self.assertNotIn("pending", self.state[REF])
        self.assertEqual(self.state[REF]["current"]["digest"], h("digest", UP, "2"))
        self.assertEqual(self.d.tags[ip.tagged(REF, "previous")], old)

    def test_a_cut_off_bad_release_still_goes_back_to_the_checked_build(self):
        """Without the note in the state, the half-done build became the one to go back to."""
        old = self.first()
        self.bad_release()
        self.cut()
        self.assertEqual(self.night(), 1)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.d.tags[REF], old)

    def test_a_run_cut_off_while_going_back_finishes_going_back(self):
        old = self.first()
        bad = self.bad_release()
        real, n = self.d.__call__, []

        def cut_second(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"]:
                n.append(cmd)
                if len(n) == 2:
                    raise KeyboardInterrupt
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", cut_second), self.assertRaises(KeyboardInterrupt):
            self.night()
        self.state = self.saved[-1]
        self.assertEqual(self.state[REF]["failed_releases"], [bad])
        self.assertEqual(self.night(), 0)
        self.assertEqual(self.d.containers["web1"]["id"], old)

    def test_a_cut_off_rehearsal_is_put_right(self):
        old = self.first()
        self.d.cut_at_compose = True
        with self.assertRaises(KeyboardInterrupt):
            ip.rehearse("web1", self.state, sleep=lambda s: None,
                        persist=lambda: self.saved.append(json.loads(json.dumps(self.state))))
        self.d.cut_at_compose = False
        self.state = self.saved[-1]
        self.assertEqual(self.night(), 0)
        self.assertEqual((self.d.tags[REF], self.d.containers["web1"]["id"]), (old, old))
        self.assertNotIn(ip.tagged(REF, "rehearse-base"), self.d.tags)

    # 4. one unhealthy container
    def two(self):
        old = self.first(("web1", "web2"))
        self.d.containers["web2"]["health"] = "unhealthy"
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        return old

    def test_an_unhealthy_container_doesnt_hold_up_the_others(self):
        old = self.two()
        self.assertEqual(self.night(("web1", "web2")), 3)          # still reported
        self.assertEqual(self.d.containers["web1"]["id"], self.d.tags[REF])
        self.assertNotEqual(self.d.tags[REF], old)
        self.assertEqual(self.d.containers["web2"]["id"], old)
        self.assertEqual(self.d.tags[ip.kept(REF, "web2")], old)

    def test_it_is_reported_until_well_and_then_catches_up(self):
        old = self.two()
        self.night(("web1", "web2"))
        self.assertEqual(self.night(("web1", "web2")), 3)
        self.assertEqual(self.d.containers["web2"]["id"], old)
        self.d.containers["web2"]["health"] = "healthy"
        self.assertEqual(self.night(("web1", "web2")), 0)
        self.assertEqual(self.d.containers["web2"]["id"], self.d.tags[REF])
        self.assertNotIn(ip.kept(REF, "web2"), self.d.tags)

    def test_one_that_fails_to_catch_up_goes_back_alone_and_isnt_tried_again(self):
        old = self.two()
        self.night(("web1", "web2"))
        self.d.containers["web2"]["health"] = "healthy"
        new, real = self.d.tags[REF], self.d.__call__

        def fails_on_new(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"] and "web2" in cmd:
                self.d.containers["web2"]["running"] = self.d.containers["web2"]["id"] == old
            return r
        with mock.patch.object(ip, "run", fails_on_new):
            self.assertEqual(self.night(("web1", "web2")), 1)
            n = len(self.ups())
            self.assertEqual(self.night(("web1", "web2")), 3)
            self.assertEqual(len(self.ups()), n)
        self.assertEqual(self.d.tags[REF], new)
        self.assertEqual((self.d.containers["web1"]["id"], self.d.containers["web2"]["id"]), (new, old))

    def test_a_lagging_container_goes_back_to_what_it_ran(self):
        old = self.two()
        self.night(("web1", "web2"))
        mid = self.d.tags[REF]
        self.d.containers["web2"]["health"] = "healthy"
        self.bad_release()
        self.assertEqual(self.night(("web1", "web2")), 1)
        self.assertEqual((self.d.containers["web1"]["id"], self.d.containers["web2"]["id"]), (mid, old))
        self.assertEqual(self.d.tags[REF], mid)

    def test_a_run_cut_off_while_one_container_goes_back_leaves_the_tag_right(self):
        """The tag is on the older image for that moment; the state said the newer one was current."""
        old = self.two()
        self.night(("web1", "web2"))
        self.d.containers["web2"]["health"] = "healthy"
        new, real = self.d.tags[REF], self.d.__call__

        def cut(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"] and self.d.tags[REF] == old:
                raise KeyboardInterrupt
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"]:
                self.d.containers["web2"]["running"] = False
            return r
        # the process dies: its finally never runs either
        with mock.patch.object(ip, "run", cut), self.assertRaises(KeyboardInterrupt):
            self.night(("web1", "web2"))
        self.d.tags[REF] = old
        self.state = self.saved[-1]
        self.assertEqual(self.state[REF]["pending"]["back"], "moving")
        self.night(("web1", "web2"))
        self.assertEqual((self.d.tags[REF], self.d.containers["web1"]["id"]), (new, new))
        self.assertEqual(self.d.containers["web2"]["id"], old)              # and web2 finished going back
        self.assertNotIn("pending", self.state[REF])
        self.assertNotIn(ip.tagged(REF, "moving"), self.d.tags)

    def test_a_tag_moved_behind_the_states_back_isnt_nothing_new(self):
        old = self.first()
        self.d.tags["other"] = self.d.upstream("example/else:1")
        self.d.tags[REF] = self.d.tags["other"]
        self.assertEqual(self.night(), 0)
        self.assertEqual(self.d.tags[REF], old)
        self.assertEqual(self.d.containers["web1"]["id"], old)

    def test_a_stale_kept_image_is_never_gone_back_to(self):
        old = self.first()
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.night()
        now = self.d.tags[REF]
        self.d.tags[ip.kept(REF, "web1")] = old          # its rmi was cut off
        self.bad_release()
        self.assertEqual(self.night(), 1)
        self.assertEqual(self.d.containers["web1"]["id"], now)

    def test_one_that_still_fails_after_going_back_is_said_every_night(self):
        self.first()
        self.bad_release()
        real = self.d.__call__

        def dead(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"]:
                self.d.containers["web1"]["running"] = False
            return r
        with mock.patch.object(ip, "run", dead):
            self.assertEqual([self.night(), self.night(), self.night()], [2, 3, 3])

    def test_a_run_killed_while_one_catches_up_is_judged_the_next_night(self):
        old = self.two()
        self.night(("web1", "web2"))
        self.d.containers["web2"]["health"] = "healthy"
        self.d.cut_at_compose = True
        with self.assertRaises(KeyboardInterrupt):
            self.night(("web1", "web2"))
        self.d.cut_at_compose = False
        self.state = self.saved[-1]
        self.assertEqual(self.d.containers["web2"]["id"], self.d.tags[REF])
        self.d.containers["web2"]["running"] = False
        real = self.d.__call__

        def fails_on_new(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"] and "web2" in cmd:
                self.d.containers["web2"]["running"] = self.d.containers["web2"]["id"] == old
            return r
        with mock.patch.object(ip, "run", fails_on_new):
            self.night(("web1", "web2"))
        self.assertEqual(self.d.containers["web2"]["id"], old)
        self.assertTrue(self.d.containers["web2"]["running"])

    def test_a_container_compose_was_replacing_when_the_run_was_killed_comes_back(self):
        self.first()
        old = self.d.tags[REF]
        self.d.upstream(version="2")
        self.cut()
        gone = self.d.containers.pop("web1")
        real = self.d.__call__

        def makes(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"] and "web1" not in self.d.containers:
                self.assertIn("/srv/web1/compose.yaml", cmd)
                self.d.containers["web1"] = dict(gone, running=True)
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", makes):
            self.assertEqual(self.night(), 0)
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))
        self.assertEqual(self.d.tags[ip.tagged(REF, "previous")], old)

    def test_a_tag_that_doesnt_take_records_nothing(self):
        """Whichever docker tag fails: the state never claims a build no container runs, and the next night is whole."""
        for words in ((f"tag {REF} ",), ("-candidate " + REF,)):
            with self.subTest(words):
                self.setUp()
                old = self.first()
                self.d.upstream(version="2")
                self.d.broken = [(("docker tag",) + words if words[0].startswith("-") else words, (1, "", "disk full"))]
                with self.assertRaises(ip.Stop):
                    self.night()
                self.assertEqual(self.state[REF]["current"]["digest"], h("digest", UP, "1"))
                self.assertEqual(self.d.containers["web1"]["id"], old)
                self.d.broken = []
                self.assertEqual(self.night(), 0)
                self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))

    def test_the_same_image_under_a_new_id_restarts_nothing(self):
        """A rebuild from BuildKit's cache gives the image a new ID around the same manifest."""
        old = self.first()
        twin = h("twin")
        self.d.images[old]["manifest"] = h("m")
        self.d.images[twin] = dict(self.d.images[old])
        self.d.tags[REF] = twin
        self.state[REF]["current"]["manifest"] = h("m")
        self.assertEqual(self.night(), 0)
        self.assertEqual(self.ups(), [])

    # 5. docker.io/
    def test_a_docker_io_name_matches_its_digest(self):
        up = "docker.io/example/tika:3.4.0.0"
        self.d.upstream(up)
        self.assertEqual(self.night(mode="build", upstream=up), 0)
        self.assertIn("patched/" + up, self.d.tags)
        self.assertEqual(ip.short_name("docker.io/library/nginx"), "nginx")
        self.assertEqual(ip.short_name("ghcr.io/library/x"), "ghcr.io/library/x")


class Entries(Case):
    """An image whose entry says more than its containers' names."""

    ML = "example/ml:stable"

    def entry(self, **kw):
        return dict({"containers": ["web1"]}, **kw)

    def run_group(self, entries, mode="run"):
        return ip.patch_group([ip.Job(up, e, self.state) for up, e in entries], mode, DAY, sleep=lambda s: None,
                              persist=lambda: self.saved.append(json.loads(json.dumps(self.state))))

    def night_of(self, entry, mode="run"):
        return self.run_group([(UP, entry)], mode)

    def start(self, entry, up=UP):
        for n in entry["containers"]:
            self.d.container(n, ref=up)                     # as it was, on the publisher's image
        self.assertEqual(self.run_group([(up, entry)], "build"), 0)
        for n in entry["containers"]:
            self.d.container(n, ref="patched/" + up)
        return self.d.tags["patched/" + up]

    def group(self):
        self.d.upstream(self.ML)
        a, b = self.entry(group="g"), {"containers": ["ml"], "group": "g"}
        self.start(a)
        self.start(b, self.ML)
        return [(UP, a), (self.ML, b)]

    def ids(self):
        return {n: c["id"] for n, c in self.d.containers.items()}


class Modes(Entries):
    """What an entry in the list can ask for."""

    # -- publisher only
    def test_publisher_only_adds_nothing_and_builds_nothing_twice(self):
        e = self.entry(layer=False)
        img = self.d.images[self.start(e)]
        self.assertTrue(img.get("plain"))
        self.assertNotIn("RUN ", self.d.last_dockerfile)
        self.assertFalse([c for c in self.d.calls if c[1] == "run"])          # nothing of theirs is even started
        n = len(self.d.calls)
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"                                 # a distribution fix isn't its business
        self.assertEqual(self.night_of(e), 0)
        self.assertFalse([c for c in self.d.calls[n:] if c[1] in ("build", "compose")])

    def test_publisher_only_needs_no_package_manager(self):
        self.d.upstream("example/distroless:1", pm=None)
        self.start(self.entry(layer=False), "example/distroless:1")

    def test_publisher_only_release_that_fails_goes_back_and_stays_out(self):
        e = self.entry(layer=False)
        old = self.start(e)
        self.d.upstream(version="2", crashes=True)
        self.assertEqual(self.night_of(e), 1)
        n = len(self.ups())
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual((self.d.containers["web1"]["id"], len(self.ups())), (old, n))

    # -- groups
    def test_a_group_where_one_fails_goes_back_together(self):
        g = self.group()
        old = self.ids()
        self.d.upstream(version="2")
        self.d.upstream(self.ML, version="2", crashes=True)
        self.assertEqual(self.run_group(g), 1)
        self.assertEqual(self.ids(), old)
        self.assertTrue(all(self.state["patched/" + up]["failed_releases"] for up, _ in g))

    def test_a_group_member_that_breaks_beside_the_new_one_counts(self):
        g = self.group()
        old = self.ids()
        self.d.upstream(version="2")
        real = self.d.__call__

        def ml_breaks(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"]:
                self.d.containers["ml"]["running"] = self.d.containers["web1"]["id"] == old["web1"]
            return r
        with mock.patch.object(ip, "run", ml_breaks):
            self.assertEqual(self.run_group(g), 1)
        self.assertEqual(self.ids(), old)

    def test_a_group_with_an_unhealthy_member_waits_whole(self):
        g = self.group()
        old = self.ids()
        self.d.upstream(version="2")
        self.d.containers["ml"]["health"] = "unhealthy"
        self.assertEqual(self.run_group(g), 3)
        self.assertEqual(self.ids(), old)
        self.assertNotIn("pending", self.state[REF])

    def test_a_group_whose_other_image_cant_be_pulled_waits_whole(self):
        g = self.group()
        old = self.ids()
        self.d.upstream(version="2")
        del self.d.registry[self.ML]
        self.assertEqual(self.run_group(g), 6)
        self.assertEqual(self.ids(), old)

    def test_a_good_group_moves_together(self):
        g = self.group()
        self.d.upstream(version="2")
        self.d.upstream(self.ML, version="2")
        self.assertEqual(self.run_group(g), 0)
        self.assertEqual({up: self.state["patched/" + up]["good"]["digest"] for up, _ in g},
                         {UP: h("digest", UP, "2"), self.ML: h("digest", self.ML, "2")})

    def test_groups_keep_the_lists_order(self):
        e = {"a:1": ["a"], "b:1": {"containers": ["b"], "group": "g"}, "c:1": ["c"], "d:1": {"containers": ["d"], "group": "g"}}
        self.assertEqual([[up for up, _ in g] for g in ip.groups(e)], [["a:1"], ["b:1", "d:1"], ["c:1"]])

    # -- disk
    def test_no_room_pulls_nothing_and_says_so(self):
        self.start(self.entry())
        self.d.upstream(version="2")
        self.free = 20.05e9
        n = len(self.d.calls)
        self.assertEqual(self.night_of(self.entry()), 3)
        self.assertFalse([c for c in self.d.calls[n:] if c[1] in ("pull", "build", "compose")])
        self.assertTrue(any("GB must stay free" in o for o in self.out), self.out)

    def test_a_group_needs_room_for_all_of_it(self):
        g = self.group()
        self.free = 20.15e9                   # each is 0.1 GB
        self.assertEqual(self.run_group(g), 3)
        self.free = 20.21e9
        self.assertEqual(self.run_group(g), 0)

    def test_the_biggest_images_leave_no_spare_copy_once_the_new_one_passed(self):
        e = self.entry(keep_previous=False)
        self.start(e)
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(e), 0)
        self.assertNotIn(ip.tagged(REF, "previous"), self.d.tags)
        self.assertEqual(self.state[REF]["previous"]["digest"], h("digest", UP, "1"))
        self.d.upstream(version="3", crashes=True)            # and until it has passed, the old one is there
        self.assertEqual(self.night_of(e), 1)
        self.assertEqual(self.state[REF]["current"]["digest"], h("digest", UP, "2"))

    # -- games
    def game(self, running, started="2026-12-01T00:00:00Z"):
        e = self.entry(game=True, layer=False)
        old = self.start(e)
        self.d.containers["web1"].update(running=running, started=started, finished="2026-12-28T00:00:00Z")
        self.d.upstream(version="2")
        return e, old

    def test_check_calls_a_stopped_game_well_and_a_crashed_one_not(self):
        e, _ = self.game(False)
        self.assertEqual(self.night_of(e, "check"), 0)
        for state, well in (({"Status": "created"}, True), ({"Status": "exited", "ExitCode": 143}, True),
                            ({"Status": "exited", "ExitCode": 1}, False), ({"Status": "restarting", "ExitCode": 0}, False),
                            ({"Status": "exited", "ExitCode": 137, "OOMKilled": True}, False),
                            ({"Status": "created", "ExitCode": 128, "Error": "driver failed"}, False), ({}, False)):
            self.assertEqual(ip.stopped_well({"State": state}), well, state)
        self.assertFalse(ip.stopped_well(None))

    # -- a new host
    def test_seed_leaves_an_app_that_is_here_and_a_full_disk_alone(self):
        e = self.entry(layer=False)
        self.d.container("web1", ref=UP)
        self.assertEqual(ip.seed({UP: e}), 0)
        self.assertNotIn(REF, self.d.tags)
        self.assertTrue(any("--build-only" in o for o in self.out))
        del self.d.containers["web1"]
        self.free = 21e9
        self.assertEqual(ip.seed({UP: e}), 3)
        self.assertNotIn(REF, self.d.tags)

    def test_seed_says_when_an_image_cant_be_made(self):
        self.d.build_fails = True
        self.assertEqual(ip.seed({UP: self.entry(layer=False)}), 3)
        self.assertNotIn(REF, self.d.tags)

    def test_seed_gives_a_new_host_its_images_and_the_first_night_makes_them_ours(self):
        e = self.entry(layer=False)
        self.assertEqual(ip.seed({UP: e}), 0)
        self.assertEqual(self.d.last_dockerfile, f"FROM {UP}\nLABEL{ip.NO_PATHS}\n")
        n = len(self.d.calls)
        self.assertEqual(ip.seed({UP: e}), 0)                  # there already: nothing pulled again
        self.assertFalse([c for c in self.d.calls[n:] if "pull" in c])
        self.d.container("web1")                               # compose's first start, on the unlabelled copy
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual(self.state[REF]["current"]["digest"], h("digest", UP, "1"))
        self.assertEqual(self.d.containers["web1"]["id"], self.d.tags[REF])
        self.assertEqual(self.night_of(e), 0)

    def test_a_running_game_is_left_alone(self):
        e, old = self.game(True)
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual((self.d.containers["web1"]["id"], self.d.tags[REF], self.ups()), (old, old, []))
        self.d.containers["web1"]["running"] = False              # stopped by the next night: now it moves
        self.assertEqual(self.night_of(e), 0)
        self.assertNotEqual(self.d.containers["web1"]["id"], old)

    def test_a_stopped_game_moves_and_stays_stopped_and_the_played_image_is_kept(self):
        e, old = self.game(False)
        self.assertEqual(self.night_of(e), 0)
        c = self.d.containers["web1"]
        self.assertEqual((c["id"], c["running"]), (self.d.tags[REF], False))
        self.assertNotIn("-d", self.ups()[0])
        self.assertEqual(self.d.tags[ip.tagged(REF, "played")], old)
        self.d.upstream(version="3")                              # version 2 was never played: 1 stays the one kept
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual(self.d.tags[ip.tagged(REF, "played")], old)
        c.update(started="2026-12-27T23:59:57Z")                  # 3 died after 3 seconds: that isn't playing
        self.d.upstream(version="3b")
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual(self.d.tags[ip.tagged(REF, "played")], old)
        three = c["id"]
        c["started"] = "2026-12-20T00:00:00Z"
        self.d.upstream(version="4")
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual(self.d.tags[ip.tagged(REF, "played")], three)

    # -- probes
    def test_a_container_that_runs_but_doesnt_answer_goes_back(self):
        e = self.entry()
        old = self.start(e)
        ip.PROBES["web1"] = [{"url": "http://x/"}]
        self.d.upstream(version="2")
        with mock.patch.object(ip, "probe", lambda p, since=None: None if self.d.containers["web1"]["id"] == old else "HTTP 502"):
            self.assertEqual(self.night_of(e), 1)
        self.assertEqual(self.d.containers["web1"]["id"], old)

    def test_an_app_that_uses_the_database_counts(self):
        self.d.container("app", ref="example/app:1", health="unhealthy")
        self.assertIn("app: unhealthy", ip.probe({"container": "app"}))
        self.d.containers["app"]["health"] = "healthy"
        self.assertIsNone(ip.probe({"container": "app"}))
        self.assertIn("app2", ip.probe({"container": "app2"}))
        # "healthy" from before the database changed says nothing, nor does it while its last check failed
        c = {"State": {"Running": True, "Health": {"Status": "healthy", "FailingStreak": 0, "Log": [
            {"Start": "2026-12-23T05:30:00.123456789-05:00"}]}}}
        with mock.patch.object(ip, "inspect", return_value=c):
            self.assertIn("not checked since", ip.probe({"container": "app"}, since=ip.when("2026-12-23T10:30:05Z")))
            self.assertIsNone(ip.probe({"container": "app"}, since=ip.when("2026-12-23T10:29:55Z")))
            ip.PROBES["app"] = [{"cmd": ["false"]}]
            with mock.patch.object(ip, "run", return_value=(1, "", "")):
                self.assertIn("app: false: exit 1", ip.probe({"container": "app"}))
            c["State"]["Health"]["FailingStreak"] = 1
            self.assertIn("last check failed", ip.probe({"container": "app"}))

    def test_a_probe_answers_for_a_slow_health_check(self):
        """ADS-B's first verdict takes 10 minutes; three of them would take half an hour of the night."""
        c = {"State": {"Running": True, "Health": {"Status": "starting"}, "StartedAt": "2020-01-01T00:00:00Z"},
             "RestartCount": 0, "Config": {"Healthcheck": {"StartPeriod": 600 * 10**9}}}
        ip.PROBES["adsb"] = [{"url": "http://x/"}]
        with mock.patch.object(ip, "probe", return_value=None):
            self.assertEqual(ip.look("adsb", c)[:2], (True, True))
            c["Config"]["Healthcheck"]["StartPeriod"] = 60 * 10**9
            self.assertEqual(ip.look("adsb", c)[:2], (False, False))
        with mock.patch.object(ip, "probe", return_value="HTTP 500"):
            c["Config"]["Healthcheck"]["StartPeriod"] = 600 * 10**9
            self.assertEqual(ip.look("adsb", c)[:2], (False, False))

    # -- coverage
    def test_a_forgotten_app_is_named_and_later_fails_the_run(self):
        self.d.container("web1")
        self.d.container("forgotten", ref="x:1")
        self.d.container("one-off-restore", ref="x:1")
        self.d.container("built", ref="built:local")
        conf = {"hosts": {"box": {UP: self.entry()}},
                "coverage": {"box": {"mode": "report", "others": {"built": "made here", "left": "moved away"}}}}
        self.assertEqual(ip.coverage(conf, "box"), 0)
        self.assertTrue(any("1 not covered: forgotten" in o for o in self.out), self.out)
        self.assertTrue(any("not here: left" in o for o in self.out), self.out)
        conf["coverage"]["box"]["mode"] = "enforce"
        self.assertEqual(ip.coverage(conf, "box"), 8)
        self.assertEqual(ip.coverage(conf, "elsewhere"), 0)
        with mock.patch.object(ip, "inspect", side_effect=ip.Stop("Docker isn't answering")):
            self.assertEqual(ip.coverage(conf, "box"), 8)
        real = ip.inspect                                       # "docker run --rm", a scan passing by, or gone since
        for passing in ({"HostConfig": {"AutoRemove": True}}, None):
            with mock.patch.object(ip, "inspect", lambda n: passing if n == "forgotten" else real(n)):
                self.assertEqual(ip.coverage(conf, "box"), 0)

    def test_an_unknown_key_is_refused(self):
        with self.assertRaises(ValueError):
            ip.Job(UP, self.entry(keep_previus=False), {})


class DbCase(Entries):

    def setUp(self):
        super().setUp()
        self.file = self.tmp / "app.db"
        with sqlite3.connect(self.file) as db:
            db.execute("CREATE TABLE t (v)")
            db.execute("INSERT INTO t VALUES ('from version 1')")
        db.close()
        self.e = self.entry(database={"sqlite": [str(self.file)]})

    def value(self, f):
        db = sqlite3.connect(f)
        try:
            return db.execute("SELECT v FROM t").fetchone()[0]
        finally:
            db.close()

    def backups(self):
        return sorted((self.tmp / "backups").glob("*/*/app.db"))

    def test_a_database_that_is_a_link_isnt_followed(self):
        """The app can write in its own folder: root would copy whatever file of the host's it points at."""
        out = self.tmp / "out"
        out.mkdir()
        for link in (self.file, self.file.parent, pathlib.Path(str(self.file) + "-wal")):
            with mock.patch.object(ip.os.path, "islink", lambda p, link=link: str(p) == str(link)):
                with self.assertRaisesRegex(ip.NoBackup, "is a link"):
                    ip.copy_sqlite(str(self.file), str(out))
            self.assertEqual(list(out.iterdir()), [])
        real, looks = os.path.islink, []

        def later(p):                                   # swapped once the copy has begun
            looks.append(p)
            return str(p) == str(self.file) and looks.count(p) > 1 or real(p)
        with mock.patch.object(ip.os.path, "islink", later), self.assertRaisesRegex(ip.NoBackup, "is a link"):
            ip.copy_sqlite(str(self.file), str(out))
        (out / "app.db").unlink()
        ip.copy_sqlite(str(self.file), str(out))
        self.assertEqual(self.value(out / "app.db"), "from version 1")

    def migrate(self, crashes=True, version="2"):
        """A release that rewrites the database as it starts, then crashes (or not)."""
        self.d.upstream(version=version, crashes=crashes)
        real, old = self.d.__call__, self.d.containers["web1"]["id"]

        def starts(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"] and self.d.containers["web1"]["id"] != old:
                self.assertTrue(os.path.exists(os.path.join(ip.HOLD, "web1")))        # autoheal held off
                with sqlite3.connect(self.file) as db:
                    db.execute("UPDATE t SET v = 'changed'")
                db.close()
            return r
        return mock.patch.object(ip, "run", starts)


class Databases(DbCase):
    """An app that changes its database on a new release: backed up first, and never put back by itself."""

    def test_a_failed_database_update_is_left_with_its_backup_named(self):
        old = self.start(self.e)
        with self.migrate():
            self.assertEqual(self.night_of(self.e), 7)
        self.assertNotEqual(self.d.containers["web1"]["id"], old)              # not put back
        self.assertEqual(self.d.tags[ip.tagged(REF, "previous")], old)         # but there to go back to
        held = self.state[REF]["held"]
        self.assertEqual(self.value(os.path.join(held["backup"], "app.db")), "from version 1")
        note = [o for o in self.out if "nothing was put back" in o][-1]
        self.assertIn(held["backup"], note)
        self.assertIn(h("digest", UP, "1"), note)
        # and nothing touches it on later nights, a newer release included
        n = len(self.ups())
        self.d.upstream(version="3")
        self.assertEqual(self.night_of(self.e), 7)
        self.assertEqual(len(self.ups()), n)

    def test_one_that_recovers_goes_on_from_there(self):
        self.start(self.e)
        with self.migrate():
            self.night_of(self.e)
        self.d.images[self.d.containers["web1"]["id"]]["crashes"] = False
        self.assertEqual(self.night_of(self.e), 0)
        self.assertNotIn("held", self.state[REF])
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))

    def test_one_a_person_put_back_isnt_updated_to_it_again(self):
        old = self.start(self.e)
        with self.migrate():
            self.night_of(self.e)
        self.d.tags[REF] = old                                                 # the README's two steps
        self.d.containers["web1"]["id"] = old
        self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.state[REF]["failed_releases"], [h("digest", UP, "2")])
        self.assertNotIn("held", self.state[REF])

    def test_one_started_from_a_seeded_image_is_backed_up_before_its_first_night_changes_it(self):
        self.assertEqual(ip.seed({UP: self.e}), 0)
        self.d.container("web1")
        self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(self.state[REF]["current"]["digest"], h("digest", UP, "1"))
        self.assertEqual(self.d.containers["web1"]["id"], self.d.tags[REF])

    def test_a_tag_moved_by_hand_is_backed_up_and_built_as_its_newest(self):
        """v3 to v4, say: the list names the new tag while the containers run the old one's patched/ image."""
        self.start(self.e)
        self.d.container("web1")                                               # on patched/<v1's tag>
        new = "example/web:v4"
        self.d.upstream(ref=new, version="4")
        self.assertEqual(self.run_group([(new, self.e)], "build"), 0)
        self.assertEqual(self.state["patched/" + new]["current"]["digest"], h("digest", new, "4"))
        self.assertEqual(len(self.backups()), 1)
        held = os.path.join(ip.HOLD, "web1")
        self.assertTrue(os.path.exists(held))
        self.assertIn(REF, self.d.tags)                                        # half of the way back
        self.assertTrue(any("Going back takes both" in o and REF in o for o in self.out))
        # not started by the next night: said, let go, and the backup asked for again
        self.assertEqual(self.run_group([(new, self.e)], "run"), 4)
        self.assertFalse(os.path.exists(held))
        self.assertTrue(any("--build-only again" in o for o in self.out))
        self.assertEqual(self.run_group([(new, self.e)], "build"), 0)
        # started, and failing: left alone every night, autoheal too, with the backup named
        self.d.container("web1", ref="patched/" + new, health="unhealthy")
        ups = len(self.ups())
        for _ in range(2):
            self.out.clear()
            self.assertEqual(self.run_group([(new, self.e)], "run"), 7)
            self.assertTrue(any(self.state["patched/" + new]["moved"]["backup"] in o for o in self.out))
        self.assertEqual((len(self.ups()), os.path.exists(held)), (ups, True))
        # well again: settled
        self.d.containers["web1"]["health"] = "healthy"
        self.assertEqual(self.run_group([(new, self.e)], "run"), 0)
        self.assertEqual((os.path.exists(held), "moved" in self.state["patched/" + new]), (False, False))

    def test_a_move_half_done_keeps_its_protection(self):
        """The app is on the new tag and its helper still on the old, or gone: the database may have changed."""
        e, new = dict(self.e, containers=["web1", "web2"]), "example/web:v4"
        self.start(e)
        for n in e["containers"]:
            self.d.container(n)
        self.d.upstream(ref=new, version="4")
        self.assertEqual(self.run_group([(new, e)], "build"), 0)
        self.d.container("web1", ref="patched/" + new)
        self.assertEqual(self.run_group([(new, e)], "run"), 7)
        gone = self.d.containers.pop("web2")
        self.assertEqual(self.run_group([(new, e)], "run"), 7)
        self.assertIn("moved", self.state["patched/" + new])
        self.assertTrue(all(os.path.exists(os.path.join(ip.HOLD, n)) for n in e["containers"]))
        self.d.containers["web2"] = gone
        self.d.container("web2", ref="patched/" + new)
        self.assertEqual(self.run_group([(new, e)], "run"), 0)
        self.assertNotIn("moved", self.state["patched/" + new])

    def test_a_tag_moved_by_hand_needs_a_good_backup_and_a_settled_start(self):
        new = "example/web:v4"
        self.start(self.e)
        self.d.container("web1")
        self.d.upstream(ref=new, version="4")
        for unsettled in ("held", "pending", "moved"):                         # v4 failed: v5 isn't the way out of it
            self.state[REF][unsettled] = {"to": {}}
            self.assertEqual(self.run_group([(new, self.e)], "build"), 3)
            self.assertEqual(self.backups(), [])
            del self.state[REF][unsettled]
        self.file.write_bytes(b"not a database, not one at all" * 200)
        self.assertEqual(self.run_group([(new, self.e)], "build"), 3)
        self.assertNotIn("patched/" + new, self.d.tags)
        self.assertFalse(os.path.exists(os.path.join(ip.HOLD, "web1")))

    def test_no_good_backup_no_update(self):
        old = self.start(self.e)
        self.d.upstream(version="2")
        self.file.write_bytes(b"not a database, not one at all" * 200)
        self.assertEqual(self.night_of(self.e), 3)
        self.assertEqual((self.d.containers["web1"]["id"], self.d.tags[REF], self.ups()), (old, old, []))
        self.assertEqual(self.backups(), [])
        self.assertNotIn("failed_releases", [k for k, v in self.state[REF].items() if k == "failed_releases" and v])

    def test_a_good_release_passes_and_three_backups_stay(self):
        self.start(self.e)
        for i in range(5):
            with mock.patch.object(ip.time, "strftime", lambda f, *a, i=i: f"2026120{i}-000000"), \
                    self.migrate(crashes=False, version=str(i + 2)):
                self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual([p.parent.name for p in self.backups()], ["20261202-000000", "20261203-000000", "20261204-000000"])

    def test_a_package_change_needs_no_backup_and_still_goes_back(self):
        old = self.start(self.e)
        self.d.repo_pkgs += "busybox-1.38-r0\n"
        bad = h("patched", self.d.registry[UP][0], self.d.repo_pkgs)
        self.d.images[bad] = dict(self.d.images[old], pkgs=self.d.repo_pkgs, crashes=True)
        self.assertEqual(self.night_of(self.e), 1)
        self.assertEqual((self.d.containers["web1"]["id"], self.backups()), (old, []))

    def test_cut_off_after_the_new_release_started_goes_on_not_back(self):
        old = self.start(self.e)
        self.d.upstream(version="2")
        self.d.cut_at_compose = True
        with self.assertRaises(KeyboardInterrupt):
            self.night_of(self.e)
        self.d.cut_at_compose = False
        self.state = self.saved[-1]
        self.assertEqual(self.night_of(self.e), 0)
        self.assertNotEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))
        self.assertNotIn("pending", self.state[REF])

    def test_cut_off_before_it_started_goes_back_and_tries_again(self):
        old = self.start(self.e)
        self.d.upstream(version="2")
        real = self.d.__call__

        def cut(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"]:
                raise KeyboardInterrupt
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", cut), self.assertRaises(KeyboardInterrupt):
            self.night_of(self.e)
        self.state = self.saved[-1]
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))
        self.assertEqual(self.d.tags[ip.tagged(REF, "previous")], old)

    def test_two_containers_on_one_database_wait_for_each_other(self):
        e = dict(self.e, containers=["web1", "web2"])
        old = self.start(e)
        self.d.containers["web2"]["health"] = "unhealthy"
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(e), 3)
        self.assertEqual(self.ids(), {"web1": old, "web2": old})

    def test_a_group_with_a_database_is_left_whole_and_recovers_whole(self):
        g = self.group()
        g[0] = (UP, dict(self.e, group="g"))
        old = self.ids()
        self.d.upstream(self.ML, version="2")
        with self.migrate():
            self.assertEqual(self.run_group(g), 7)
        self.assertEqual(self.ids()["ml"], old["ml"])                          # the night never got to it
        self.assertEqual(self.run_group(g), 7)
        self.assertEqual(self.state["patched/" + self.ML]["failed_releases"], [])
        self.d.images[self.d.containers["web1"]["id"]]["crashes"] = False
        self.assertEqual(self.run_group(g), 0)
        self.assertEqual(self.d.containers["ml"]["id"], self.d.tags["patched/" + self.ML])
        self.assertEqual(self.state["patched/" + self.ML]["good"]["digest"], h("digest", self.ML, "2"))

    def test_patience_counts_the_end_not_the_way(self):
        """Unhealthy and restarting while it changes its database, then well: that is a pass."""
        looks = iter(["unhealthy", "starting", "unhealthy"] + ["healthy"] * 50)

        def c():
            return [{"State": {"Running": True, "Health": {"Status": next(looks)}, "StartedAt": "x"}, "RestartCount": 2}]

        with mock.patch.object(ip, "inspect", lambda n: c()[0]):
            self.assertTrue(ip.wait_ok("db", sleep=lambda s: None, patient=1800)[0])
        with mock.patch.object(ip, "inspect", lambda n: {"State": {"Running": True, "StartedAt": str(next(n_)),
                                                                   "Health": {"Status": "healthy"}}}):
            n_ = iter(range(10**6))                       # healthy each time, but never the same start: a crash loop
            self.assertFalse(ip.wait_ok("db", sleep=lambda s: None, patient=1800)[0])

    def test_a_postgres_dump_is_read_to_its_end(self):
        """The commands, against a stand-in docker: a dump whose data can't be read is no backup."""
        for data_ok in (True, False):
            with self.subTest(data_ok=data_ok):
                folder = self.tmp / f"pg-{data_ok}"
                folder.mkdir()
                seen = []

                def stand_in(cmd, stdin=None, stdout=None, **kw):
                    seen.append(cmd)
                    if stdout not in (None, ip.subprocess.PIPE):
                        stdout.write(b"PGDMP...")
                    bad = "-f" in cmd and not data_ok
                    return types.SimpleNamespace(returncode=int(bad), stdout=b"1; TABLE DATA public t", stderr=b"truncated")
                with mock.patch.object(ip.subprocess, "run", stand_in):
                    if data_ok:
                        ip.dump_postgres({"container": "app-db", "db": "app"}, str(folder))
                        self.assertEqual(sorted(f.name for f in folder.iterdir()), ["app.dump", "roles.sql"])
                    else:
                        with self.assertRaisesRegex(ip.NoBackup, "truncated"):
                            ip.dump_postgres({"container": "app-db", "db": "app"}, str(folder))
                self.assertIn(["docker", "exec", "-i", "app-db", "pg_restore", "-f", "/dev/null"], seen)

    def test_no_database_update_beside_an_autoheal_that_doesnt_know_the_hold(self):
        old = self.start(self.e)
        self.d.upstream(version="2")
        pathlib.Path(ip.AUTOHEAL).write_text("docker restart", encoding="utf-8")
        self.assertEqual(self.night_of(self.e), 3)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        pathlib.Path(ip.AUTOHEAL).write_text(f"[ -s {ip.HOLD}/x ]", encoding="utf-8")
        self.assertEqual(self.night_of(self.e), 0)

    def test_a_group_put_back_by_hand_gets_its_other_tag_back(self):
        g = self.group()
        g[0] = (UP, dict(self.e, group="g"))
        old, ml = self.ids(), self.d.tags["patched/" + self.ML]
        self.d.upstream(self.ML, version="2")
        with self.migrate():
            self.assertEqual(self.run_group(g), 7)
        self.d.tags[REF] = self.d.containers["web1"]["id"] = old["web1"]
        self.assertEqual(self.run_group(g), 0)
        self.assertEqual((self.ids(), self.d.tags["patched/" + self.ML]), (old, ml))

    def test_the_mongo_password_is_never_on_a_command_line(self):
        cmd = ip.MONGO.format(tool="mongodump", more="")
        self.assertIn("""--config <(printf "password: '%s'\\n" "$MONGO_INITDB_ROOT_PASSWORD")""", cmd)
        self.assertNotIn("--password", cmd)

    # -- what a review found
    def compose_refuses(self, e, nights=2):
        """compose itself fails (a bad .env): the release was never started."""
        old = self.start(e)
        self.d.upstream(version="2")
        self.d.broken = [(("compose",), (1, "", "invalid .env"))]
        self.assertEqual(self.night_of(e), 1)
        self.assertEqual((self.d.containers["web1"]["id"], self.d.tags[REF]), (old, old))
        self.assertNotIn("held", self.state[REF])
        self.assertEqual(self.state[REF]["failed_releases"], [])       # not the release's fault
        return old

    def test_a_release_compose_never_started_isnt_held_and_gets_its_own_backup_later(self):
        for layer in (True, False):
            with self.subTest(layer=layer):
                self.setUp()
                self.compose_refuses(dict(self.e, layer=layer))
                self.d.broken = []
                n = len(self.backups())
                self.assertEqual(self.night_of(dict(self.e, layer=layer)), 0)
                self.assertEqual(len(self.backups()), n + 1)
                self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))

    def test_an_app_that_is_down_isnt_moved_to_a_new_release(self):
        old = self.start(self.e)
        c = self.d.containers.pop("web1")
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(self.e), 3)
        self.assertEqual((self.d.tags[REF], self.state[REF]["current"]["digest"]), (old, h("digest", UP, "1")))
        self.assertTrue(any("web1: not here" in o for o in self.out), self.out)
        self.d.containers["web1"] = c
        self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual(len(self.backups()), 1)

    def test_docker_not_answering_never_reads_as_someone_went_back(self):
        self.start(self.e)
        with self.migrate():
            self.night_of(self.e)
        bad = self.d.containers["web1"]["id"]
        self.d.images[bad]["crashes"] = False                                  # it recovered meanwhile
        for words in (("docker inspect",), ("Descriptor",)):
            with self.subTest(words):
                self.d.broken = [(words, (1, "", "context deadline exceeded"))]
                with self.assertRaises(ip.Stop):
                    self.night_of(self.e)
                self.assertEqual(self.d.containers["web1"]["id"], bad)
                self.assertEqual(self.state[REF]["failed_releases"], [])
        self.d.broken = []
        self.assertEqual(self.night_of(self.e), 0)
        self.assertFalse(pathlib.Path(ip.HOLD, "web1").exists())
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))

    def test_a_blocked_release_a_person_took_stays(self):
        self.start(self.e)
        with self.migrate():
            self.night_of(self.e)
        two = self.d.containers["web1"]["id"]
        self.state[REF].pop("held")
        self.state[REF]["failed_releases"] = [h("digest", UP, "2")]
        self.d.images[two]["crashes"] = False
        self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual(ip.release_of(ip.inspect("web1")), h("digest", UP, "2"))       # never old code on its data
        self.assertEqual(self.state[REF]["failed_releases"], [])

    def test_autoheal_stays_off_an_app_left_alone_until_it_is_settled(self):
        self.start(self.e)
        with self.migrate():
            self.night_of(self.e)
        f = pathlib.Path(ip.HOLD, "web1")
        self.assertEqual(f.read_text(encoding="utf-8"), "held")
        f.unlink()                                                             # someone tidied it away
        self.night_of(self.e)
        self.assertEqual(f.read_text(encoding="utf-8"), "held")
        self.d.images[self.d.containers["web1"]["id"]]["crashes"] = False
        self.night_of(self.e)
        self.assertFalse(f.exists())

    def test_a_backup_the_state_names_is_never_pruned_and_half_a_one_never_counts(self):
        self.start(self.e)
        with self.migrate():
            self.night_of(self.e)
        held = self.state[REF]["held"]["backup"]
        half = pathlib.Path(held).with_name("20991231-000000.part")
        half.mkdir()
        job = ip.Job(UP, self.e, self.state)
        for i in range(5):
            with mock.patch.object(ip.time, "strftime", lambda f, *a, i=i: f"2027010{i}-000000"):
                self.assertTrue(ip.back_up(job))
        self.assertTrue(pathlib.Path(held, "app.db").exists())
        self.assertFalse(half.exists())
        self.assertEqual(len(self.backups()), 4)

    def test_too_late_in_the_run_no_database_update_starts(self):
        old = self.start(self.e)
        self.d.upstream(version="2")
        with mock.patch.object(ip, "ENDS", ip.time.monotonic() + 1800):
            self.assertEqual(self.night_of(self.e), 3)
        self.assertEqual((self.d.containers["web1"]["id"], self.backups()), (old, []))

    def test_no_patience_still_means_no_going_back(self):
        e = dict(self.e, wait=0)
        self.start(e)
        with self.migrate():
            self.assertEqual(self.night_of(e), 7)

    def test_a_killed_group_goes_on_as_a_group(self):
        g = self.group()
        g[0] = (UP, dict(self.e, group="g"))
        self.d.upstream(version="2")
        self.d.upstream(self.ML, version="2")
        self.d.cut_at_compose = True
        with self.assertRaises(KeyboardInterrupt):
            self.run_group(g)
        self.d.cut_at_compose = False
        self.state = self.saved[-1]
        self.assertEqual(self.run_group(g), 0)
        self.assertEqual({up: ip.release_of(ip.inspect(n)) for up, n in ((UP, "web1"), (self.ML, "ml"))},
                         {UP: h("digest", UP, "2"), self.ML: h("digest", self.ML, "2")})
        self.assertFalse(any("going back" in o for o in self.out), self.out)

    def test_two_containers_one_never_reached_follows_with_its_own_backup(self):
        e = dict(self.e, containers=["web1", "web2"])
        old = self.start(e)
        with self.migrate():
            self.assertEqual(self.night_of(e), 7)
        self.assertEqual(self.d.containers["web2"]["id"], old)
        self.d.images[self.d.containers["web1"]["id"]]["crashes"] = False
        n = len(self.backups())
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual(self.d.containers["web2"]["id"], self.d.tags[REF])
        self.assertEqual(len(self.backups()), n + 1)


class SecondReview(DbCase):
    """What a second review found."""

    def cut(self, e=None, **kw):
        """The run is killed right after the new release started."""
        e = e or self.e
        old = self.start(e)
        self.d.upstream(version="2")
        self.d.cut_at_compose = True
        with self.assertRaises(KeyboardInterrupt):
            self.night_of(e)
        self.d.cut_at_compose = False
        self.state = self.saved[-1]
        return old

    def test_removed_after_a_cut_off_update_it_goes_on_and_never_back(self):
        old = self.cut()
        self.d.remove("web1")
        on = []
        real = self.d.__call__

        def watch(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"]:
                on.append(self.d.containers["web1"]["id"])
            return r
        with mock.patch.object(ip, "run", watch):
            self.assertEqual(self.night_of(self.e), 0)
        self.assertTrue(on and old not in on, on)
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))

    def test_a_tag_moved_after_a_cut_off_update_is_held_not_followed(self):
        old = self.cut()
        self.d.tags[REF] = old
        new = self.d.containers["web1"]["id"]
        self.assertEqual(self.night_of(self.e), 7)
        self.assertEqual(self.d.containers["web1"]["id"], new)

    def test_docker_gone_halfway_leaves_autoheal_off_until_the_next_run(self):
        self.start(self.e)
        self.d.upstream(version="2")
        real = self.d.__call__

        def dies(cmd, timeout=900, cwd=None):
            r = real(cmd, timeout, cwd)
            if cmd[:2] == ["docker", "compose"]:
                self.d.broken = [(("docker inspect",), (1, "", "Cannot connect to the Docker daemon"))]
            return r
        with mock.patch.object(ip, "run", dies), self.assertRaises(ip.Stop):
            self.night_of(self.e)
        f = pathlib.Path(ip.HOLD, "web1")
        self.assertTrue(f.exists())
        self.d.broken = []
        self.assertEqual(self.night_of(self.e), 0)
        self.assertFalse(f.exists())

    def test_a_missing_socket_is_not_a_missing_container(self):
        self.d.broken = [(("docker inspect",), (1, "[]", "dial unix /var/run/docker.sock: connect: no such file or directory"))]
        with self.assertRaises(ip.Stop):
            ip.inspect("web1")

    def test_catching_up_never_follows_a_tag_the_state_doesnt_know(self):
        for e in (self.e, self.entry()):
            with self.subTest(db="database" in e):
                self.setUp()
                old = self.start(e)
                self.state[REF]["failed_releases"] = [h("digest", UP, "2")]
                self.d.upstream(version="2")
                stray = h("stray")
                self.d.images[stray] = dict(self.d.images[old], labels={ip.LABEL + ".digest": h("digest", UP, "2")})
                self.d.tags[REF] = stray
                with mock.patch.object(ip, "is_current", lambda j: True):
                    self.assertEqual(self.night_of(e), 3)
                self.assertEqual(self.d.containers["web1"]["id"], old)

    def test_build_only_refuses_a_database_app_that_isnt_here_or_isnt_settled(self):
        old = self.start(self.e)
        self.d.remove("web1")
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(self.e, "build"), 3)
        self.assertEqual(self.d.tags[REF], old)

    def test_a_way_back_compose_refuses_is_tried_again_and_the_release_stays_blocked(self):
        e = self.entry()
        old = self.start(e)
        self.d.upstream(version="2", crashes=True)
        real, ups = self.d.__call__, []

        def refuses(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"]:
                ups.append(cmd)
                if len(ups) > 1:
                    return 1, "", "invalid .env"
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", refuses):
            self.assertEqual(self.night_of(e), 2)
            self.assertIn("pending", self.state[REF])
            self.assertEqual(self.night_of(e), 2)
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.state[REF]["failed_releases"], [h("digest", UP, "2")])
        self.assertNotIn("pending", self.state[REF])

    def test_previous_is_what_ran_when_the_tag_had_moved(self):
        old = self.start(self.e)
        stray = h("stray")
        self.d.images[stray] = dict(self.d.images[old])
        self.d.tags[REF] = stray
        with self.migrate():
            self.assertEqual(self.night_of(self.e), 7, self.out)
        self.assertEqual(self.d.tags[ip.tagged(REF, "previous")], old)

    def test_an_unreadable_package_list_changes_nothing(self):
        old = self.start(self.entry())
        for name in ("fingerprint", "upstream_fingerprint"):
            with self.subTest(name), mock.patch.object(ip, name, lambda *a: None):
                self.assertEqual(self.night_of(self.entry()), 3)
                self.assertEqual((self.d.containers["web1"]["id"], self.ups()), (old, []))

    def test_no_room_left_after_the_backup(self):
        old = self.start(self.e)
        self.d.upstream(version="2")
        real = ip.back_up

        def big(job):
            self.free = 15e9
            return real(job)
        with mock.patch.object(ip, "back_up", big):
            self.assertEqual(self.night_of(self.e), 3)
        self.assertEqual((self.d.containers["web1"]["id"], self.d.tags[REF]), (old, old))

    def test_a_publisher_going_back_to_an_older_release_isnt_followed(self):
        self.start(self.e)
        with self.migrate(crashes=False):
            self.assertEqual(self.night_of(self.e), 0)
        two = self.d.containers["web1"]["id"]
        self.d.upstream(version="1")
        self.assertEqual(self.night_of(self.e), 3)
        self.assertEqual(self.night_of(self.e), 0)                             # said once
        self.assertEqual(self.d.containers["web1"]["id"], two)
        self.d.upstream(version="3")
        self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "3"))

    def test_a_package_fix_that_fails_doesnt_block_the_release_in_use(self):
        """web2 can't run release 2 and stays on 1: web1 keeps getting 2's package fixes, and nobody goes back for it."""
        e = self.entry(containers=["web1", "web2"])
        self.start(e)
        self.d.containers["web2"]["health"] = "unhealthy"
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(e), 3)
        self.d.containers["web2"]["health"] = "healthy"
        one = self.d.containers["web2"]["id"]
        self.state[REF]["behind_failed"] = {"web2": self.d.tags[REF]}
        self.d.repo_pkgs += "zlib-1.3.2-r0\n"
        self.assertEqual(self.night_of(e), 3)
        self.assertEqual(self.d.containers["web2"]["id"], one)
        self.assertEqual(self.d.containers["web1"]["id"], self.d.tags[REF])
        self.assertIn("zlib", self.d.images[self.d.tags[REF]]["pkgs"])
        self.assertEqual(self.state[REF]["failed_releases"], [])

    def test_restarts_from_before_tonight_dont_count(self):
        e = self.entry(containers=["web1", "web2"])
        self.start(e)
        self.d.containers["web2"]["restarts"] = 3
        self.d.upstream(version="2", crashes=True)
        self.assertEqual(self.night_of(e), 1)                                  # not 2: web2 was never touched
        self.assertFalse(any("STILL FAILING" in o for o in self.out), self.out)

    def test_a_game_a_cut_off_run_took_away_is_made_again_stopped(self):
        e = self.entry(game=True, layer=False)
        self.start(e)
        self.d.containers["web1"]["running"] = False
        self.d.upstream(version="2")
        real = self.d.__call__

        def cut(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"]:
                self.d.remove("web1")
                raise KeyboardInterrupt
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", cut), self.assertRaises(KeyboardInterrupt):
            self.night_of(e)
        self.state = self.saved[-1]
        self.assertEqual(self.night_of(e), 0)
        self.assertFalse(self.d.containers["web1"]["running"])
        self.assertNotIn("remaking", self.state[REF])

    def killed_after(self, does, e):
        """The run is killed inside its first compose command, which got as far as does()."""
        real = self.d.__call__

        def cut(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"]:
                does()
                raise KeyboardInterrupt
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", cut), self.assertRaises(KeyboardInterrupt):
            self.night_of(e)
        self.state = self.saved[-1]

    def test_one_compose_had_only_stopped_is_started_again(self):
        for e in (self.entry(), self.e):
            with self.subTest(db="database" in e):
                self.setUp()
                self.start(e)
                self.d.upstream(version="2")
                web = self.d.containers["web1"]
                self.killed_after(lambda: web.update(running=False), e)
                self.assertEqual(self.night_of(e), 0)
                self.assertTrue(self.d.containers["web1"]["running"])
                self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))

    def test_a_new_database_container_never_started_is_started(self):
        self.start(self.e)
        self.d.upstream(version="2")
        web = self.d.containers["web1"]
        self.killed_after(lambda: web.update(running=False, status="created", id=self.d.tags[REF]), self.e)
        self.assertEqual(self.night_of(self.e), 0)
        self.assertTrue(web["running"])
        self.assertEqual(self.state[REF]["good"]["digest"], h("digest", UP, "2"))

    def test_what_a_cut_off_compose_left_beside_it_goes(self):
        self.start(self.entry())
        mine, other = "0123456789ab_web1", "0123456789ab_web12"
        for n in (mine, other):
            self.d.container(n)
            self.d.containers[n]["status"] = "created"
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(self.entry()), 0)
        self.assertNotIn(mine, self.d.containers)
        self.assertIn(other, self.d.containers)

    def test_compose_failing_after_it_stopped_the_old_one(self):
        """No cut-off: compose stops the old container, then gives up. It is started again, on the image it had."""
        for e in (self.entry(), self.e):
            with self.subTest(db="database" in e):
                self.setUp()
                old = self.start(e)
                self.d.upstream(version="2")
                real = self.d.__call__

                def half(cmd, timeout=900, cwd=None):
                    if cmd[:2] == ["docker", "compose"]:
                        self.d.containers["web1"]["running"] = False
                        return 1, "", "context deadline exceeded"
                    return real(cmd, timeout, cwd)
                with mock.patch.object(ip, "run", half):
                    self.assertEqual(self.night_of(e), 1)
                self.assertEqual((self.d.containers["web1"]["id"], self.d.containers["web1"]["running"]), (old, True))
                self.assertNotIn("pending", self.state[REF])

    def test_a_catch_up_compose_refuses_is_tried_again(self):
        e = self.entry(containers=["web1", "web2"])
        self.start(e)
        self.d.containers["web2"]["health"] = "unhealthy"
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(e), 3)
        self.d.containers["web2"]["health"] = "healthy"
        self.d.broken = [(("compose",), (1, "", "invalid .env"))]
        self.assertEqual(self.night_of(e), 1)
        self.d.broken = []
        self.assertEqual(self.night_of(e), 0)
        self.assertEqual(self.d.containers["web2"]["id"], self.d.tags[REF])

    def test_an_older_release_isnt_taken_because_another_container_still_runs_it(self):
        e = dict(self.e, containers=["web1", "web2"])
        self.start(e)
        self.state[REF]["left"] = [h("digest", UP, "1")]
        self.d.upstream(version="2")
        self.assertEqual(self.night_of(e), 0)
        two = self.d.containers["web1"]["id"]
        self.d.containers["web2"]["id"] = self.d.tags[ip.tagged(REF, "previous")]
        self.d.upstream(version="1")
        self.assertEqual(self.night_of(e), 3)
        self.assertEqual(self.d.containers["web1"]["id"], two)

    def test_a_member_with_nothing_new_that_fails_keeps_the_group_held(self):
        g = self.group()
        g[0] = (UP, dict(self.e, group="g"))
        self.d.upstream(version="2")
        real = self.d.__call__

        def breaks_ml(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"]:
                self.d.containers["ml"]["health"] = "unhealthy"
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", breaks_ml):
            self.assertEqual(self.run_group(g), 7)
        self.assertEqual(self.run_group(g), 7)
        self.assertTrue(pathlib.Path(ip.HOLD, "ml").exists())
        self.d.containers["ml"]["health"] = "healthy"
        self.assertEqual(self.run_group(g), 0)
        self.assertFalse(pathlib.Path(ip.HOLD, "ml").exists())

    def test_a_group_held_up_by_a_blocked_member_says_so(self):
        g = self.group()
        self.d.upstream(version="2")
        self.d.upstream(self.ML, version="2")
        self.state[REF]["failed_releases"] = [h("digest", UP, "2")]
        self.assertEqual(self.run_group(g), 3)

    def test_a_rehearsal_that_cant_go_back_is_put_right_by_the_night(self):
        old = self.start(self.entry())
        real, ups = self.d.__call__, []

        def refuses(cmd, timeout=900, cwd=None):
            if cmd[:2] == ["docker", "compose"]:
                ups.append(cmd)
                if len(ups) > 1:
                    return 1, "", "invalid .env"
            return real(cmd, timeout, cwd)
        with mock.patch.object(ip, "run", refuses):
            self.assertEqual(ip.rehearse("web1", self.state, sleep=lambda s: None), 2)
        self.assertNotEqual(self.d.containers["web1"]["id"], old)
        self.assertEqual(self.night_of(self.entry()), 0)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertNotIn(ip.tagged(REF, "rehearse-base"), self.d.tags)

    def test_a_rehearsal_never_goes_back_to_a_stale_kept_image(self):
        old = self.start(self.e)
        with self.migrate(crashes=False):
            self.assertEqual(self.night_of(self.e), 0)
        two = self.d.containers["web1"]["id"]
        self.d.tags[ip.kept(REF, "web1")] = old             # a run cut off before it took this away
        self.assertEqual(ip.rehearse("web1", self.state, sleep=lambda s: None), 0)
        self.assertNotIn("pending", self.state[REF])
        self.assertEqual(self.night_of(self.e), 0)
        self.assertEqual(self.d.containers["web1"]["id"], two)

    def test_check_and_plan_name_one_that_isnt_here(self):
        self.start(self.entry())
        self.d.remove("web1")
        self.assertEqual(self.night_of(self.entry(), "check"), 3)
        self.night_of(self.entry(), "plan")
        self.assertIn("web1: not here", self.out)

    def test_a_mongo_archive_cut_short_is_no_backup(self):
        import gzip
        import random
        whole = gzip.compress(random.Random(1).randbytes(200_000))
        for data in (whole, whole[:-5000]):
            with self.subTest(len(data)):
                folder = self.tmp / f"m{len(data)}"
                folder.mkdir()
                with mock.patch.object(ip, "run_to_file", lambda cmd, out: pathlib.Path(out).write_bytes(data)), \
                        mock.patch.object(ip, "read_from_file", lambda cmd, out: ""):
                    if data is whole:
                        ip.dump_mongo({"container": "m"}, str(folder))
                    else:
                        with self.assertRaisesRegex(ip.NoBackup, "cut short"):
                            ip.dump_mongo({"container": "m"}, str(folder))


class Probe(unittest.TestCase):
    """Against a real server on this machine."""

    def setUp(self):
        import http.server
        import threading

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(int(self.path[1:4]))
                self.send_header("Location", "http://127.0.0.1:1/")
                self.end_headers()
                self.wfile.write(b'{"success":true}')

            def log_message(self, *a):
                pass
        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.u = f"http://127.0.0.1:{srv.server_port}/"

    def test_verdicts(self):
        ok = [{"url": self.u + "200"}, {"url": self.u + "302"}, {"url": self.u + "200", "expect": "true"},
              {"url": self.u + "403", "status": [403]}]
        bad = [{"url": self.u + "500"}, {"url": self.u + "403"}, {"url": self.u + "200", "expect": "false"},
               {"url": self.u + "200", "status": [403]}, {"url": "http://127.0.0.1:1/"}]
        for p in ok:
            self.assertIsNone(ip.probe(p), p)
        for p in bad:
            self.assertTrue(ip.probe(p), p)

    def test_a_command(self):
        self.assertIsNone(ip.probe({"cmd": [sys.executable, "-c", ""]}))
        self.assertIn("exit 4", ip.probe({"cmd": [sys.executable, "-c", "import sys; sys.exit(4)"]}))


class Network(unittest.TestCase):
    """Asked when a check fails: does this machine reach the registry? Never from a test: urlopen is replaced."""

    def ask(self, upstream, outcome, docker=0):
        with mock.patch.object(ip, "run", return_value=(docker, "", "")), \
                mock.patch.object(ip.urllib.request, "urlopen", side_effect=outcome) as u:
            return ip.network_ok(upstream), [c.args[0] for c in u.call_args_list]

    def test_an_answer_of_any_kind_is_a_network(self):
        no_token = ip.urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
        self.assertEqual(self.ask("nginx:alpine", no_token), (True, ["https://registry-1.docker.io/v2/"]))
        self.assertEqual(self.ask("docker.io/apache/tika:3", no_token)[1], ["https://registry-1.docker.io/v2/"])
        self.assertEqual(self.ask("ghcr.io/a/b:1", no_token)[1], ["https://ghcr.io/v2/"])

    def test_no_answer_twice_isnt(self):
        ok, urls = self.ask("a/b:1", ip.urllib.error.URLError("no DNS"))
        self.assertEqual((ok, len(urls)), (False, 2))

    def test_a_dead_docker_isnt(self):
        self.assertEqual(self.ask("a/b:1", None, docker=1), (False, []))


class Health(unittest.TestCase):
    def c(self, **kw):
        st = {"Running": True, "Restarting": False, "StartedAt": "2020-01-01T00:00:00Z"}
        st.update(kw.pop("state", {}))
        return dict({"State": st, "RestartCount": 0}, **kw)

    def test_verdicts(self):
        self.assertEqual(ip.health(self.c())[:2], (True, True))
        self.assertEqual(ip.health(self.c(state={"Health": {"Status": "starting"}}))[:2], (False, False))
        self.assertEqual(ip.health(self.c(state={"Health": {"Status": "unhealthy"}}))[:2], (False, True))
        self.assertEqual(ip.health(self.c(state={"Running": False, "Status": "exited"}))[:2], (False, True))
        self.assertEqual(ip.health(self.c(RestartCount=1))[:2], (False, True))
        self.assertTrue(ip.health(self.c(RestartCount=1), restarts=False)[0])

    def test_just_started_without_healthcheck_waits(self):
        now = ip.dt.datetime.now(ip.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        self.assertEqual(ip.health(self.c(state={"StartedAt": now}))[:2], (False, False))

    def test_tagged(self):
        self.assertEqual(ip.tagged("patched/a/b:2", "previous"), "patched/a/b:2-previous")
        self.assertEqual(ip.tagged("patched/reg:5000/b", "x"), "patched/reg:5000/b:latest-x")


@unittest.skipIf(os.name == "nt", "POSIX locks")
class Busy(unittest.TestCase):
    def test_a_lock_another_process_holds_is_busy_and_a_free_one_isnt(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            lock, free = os.path.join(d, "lock"), os.path.join(d, "free")
            for f in (lock, free):
                open(f, "w").close()
            code = ("import fcntl, os, sys, time; fd = os.open(sys.argv[1], os.O_RDWR); fcntl.lockf(fd, fcntl.LOCK_EX); "
                    "print('held', flush=True); time.sleep(30)")
            holder = subprocess.Popen([sys.executable, "-c", code, lock], stdout=subprocess.PIPE, text=True)
            try:
                self.assertEqual(holder.stdout.readline().strip(), "held")
                self.assertEqual(ip.busy((lock, free, os.path.join(d, "missing"))), [lock])
            finally:
                holder.kill()
                holder.wait()
            self.assertEqual(ip.busy((lock,)), [])


class Rehearse(Case):
    def test_broken_copy_fails_and_goes_back(self):
        old = self.first()
        self.assertEqual(ip.rehearse("web1", sleep=lambda s: None), 0)
        self.assertEqual(self.d.tags[REF], old)
        self.assertEqual(self.d.containers["web1"]["id"], old)
        self.assertNotIn(ip.tagged(REF, "rehearse-base"), self.d.tags)
        self.assertTrue(any("failed, as it must" in m for m in self.out))

    def test_not_patched_is_refused(self):
        self.d.container("web1", ref=UP)
        self.assertEqual(ip.rehearse("web1", sleep=lambda s: None), 3)


class Main(Case):
    def setUp(self):
        super().setUp()
        sys.modules.setdefault("fcntl", types.SimpleNamespace(flock=lambda *a: None, LOCK_EX=2, LOCK_NB=4))
        conf = pathlib.Path(ip.STATE).with_name("conf.json")
        conf.write_text(json.dumps({"hosts": {"box": {UP: ["web1"]}}}), encoding="utf-8")
        self.conf = str(conf)

    def test_worst_code_wins_and_state_is_saved(self):
        self.d.container("web1", ref=UP)
        with mock.patch.object(ip.time, "sleep"), mock.patch.object(ip, "busy", return_value=[]):
            self.assertEqual(ip.main(["--host", "box", "--config", self.conf]), 4)
        self.assertIn(REF, json.loads(pathlib.Path(ip.STATE).read_text(encoding="utf-8")))

    def main(self, *args):
        with mock.patch.object(ip.time, "sleep"), mock.patch.object(ip, "busy", return_value=[]):
            return ip.main(["--host", "box", "--config", self.conf, *args])

    def test_build_only_takes_names_and_leaves_the_rest_alone(self):
        self.d.upstream("example/other:1")
        pathlib.Path(self.conf).write_text(json.dumps({"hosts": {"box": {UP: ["web1"], "example/other:1": ["o"]}}}),
                                           encoding="utf-8")
        self.assertEqual(self.main("--build-only", "example/other:1"), 0)
        self.assertIn("patched/example/other:1", self.d.tags)
        self.assertNotIn(REF, self.d.tags)
        self.assertEqual(self.main("--build-only", "example/typo:1"), 3)
        with self.assertRaises(SystemExit), mock.patch.object(sys, "stderr"):
            self.main("--build-only")

    def test_a_run_killed_at_the_second_image_keeps_the_first_ones_state(self):
        self.d.upstream("example/other:1")
        pathlib.Path(self.conf).write_text(json.dumps({"hosts": {"box": {UP: ["web1"], "example/other:1": ["o"]}}}),
                                           encoding="utf-8")
        real = ip.patch_group

        def killed(jobs, *a, **kw):
            if jobs[0].upstream != UP:
                raise KeyboardInterrupt
            return real(jobs, *a, **kw)
        self.d.container("web1", ref=UP)
        with mock.patch.object(ip, "patch_group", killed), self.assertRaises(KeyboardInterrupt):
            self.main()
        self.assertIn("current", json.loads(pathlib.Path(ip.STATE).read_text(encoding="utf-8"))[REF])

    def test_a_host_that_isnt_listed_says_so(self):
        """A renamed host, or a list that lost it: nothing is updated there any more, which must not read as fine."""
        self.assertEqual(ip.main(["--host", "other", "--config", self.conf]), 3)
        self.assertEqual(self.d.calls, [])

    def test_a_list_or_state_that_cant_be_read_stops_the_run(self):
        self.d.container("web1", ref=UP)
        pathlib.Path(ip.STATE).write_text("{half", encoding="utf-8")
        self.assertEqual(self.main(), 3)
        self.assertEqual(pathlib.Path(ip.STATE).read_text(encoding="utf-8"), "{half")      # not written over either
        pathlib.Path(ip.STATE).unlink()
        pathlib.Path(self.conf).write_text("{", encoding="utf-8")
        self.assertEqual(self.main(), 3)
        self.assertEqual(self.d.calls, [])

    def test_busy_apt_waits_then_gives_up(self):
        with mock.patch.object(ip.time, "sleep"), mock.patch.object(ip, "busy", return_value=["/var/lib/dpkg/lock"]):
            self.assertEqual(ip.main(["--host", "box", "--config", self.conf]), 5)
        self.assertFalse([c for c in self.d.calls if c[0] == "docker"])

    def test_the_example_list_is_a_good_one(self):
        conf = json.loads((HERE / "image_patch.example.json").read_text(encoding="utf-8"))
        ip.use_settings(conf, "myhost")
        for host, images in conf["hosts"].items():
            seen = []
            for up, entry in images.items():
                self.assertRegex(up, r"^[a-z0-9./-]+:[\w.-]+$", host)
                seen += ip.Job(up, entry, {}).names                       # refuses a key it doesn't know
            self.assertEqual(len(seen), len(set(seen)), host)             # one updater each
            self.assertFalse(set(seen) & set(conf["coverage"][host]["others"]))


class KeepSettings(unittest.TestCase):
    NAMES = ("LABEL", "TIMER", "TIMEZONE", "RUNBOOK", "DOCS", "ROOM_LEFT", "KEEP_BACKUPS", "AUTOHEAL", "PRUNE")

    def setUp(self):
        for n in self.NAMES:                                              # put back after each test
            p = mock.patch.object(ip, n, getattr(ip, n))
            p.start()
            self.addCleanup(p.stop)


class Settings(KeepSettings):

    def test_none_changes_nothing(self):
        before = [getattr(ip, n) for n in self.NAMES]
        ip.use_settings({}, "box")
        self.assertEqual([getattr(ip, n) for n in self.NAMES], before)

    def test_they_are_taken_and_one_host_can_differ(self):
        conf = {"settings": {"timer": "05:30", "timezone": "America/New_York", "label": "com.example.patch",
                             "keep_free_gb": 5, "prune": True, "hosts": {"other": {"timer": "03:50"}}}}
        ip.use_settings(conf, "box")
        self.assertEqual((ip.LABEL, ip.ROOM_LEFT, ip.PRUNE), ("com.example.patch", 5e9, True))
        self.assertIn("OnCalendar=*-*-* 05:30:00 America/New_York\n", ip.timer_unit())
        ip.use_settings(conf, "other")
        self.assertIn("OnCalendar=*-*-* 03:50:00 America/New_York\n", ip.timer_unit())

    def test_the_hosts_own_time_zone_is_the_default(self):
        self.assertRegex(ip.timer_unit(), r"OnCalendar=\*-\*-\* \d\d:\d\d:00\n")

    def test_a_wrong_one_is_refused(self):
        for bad in ({"tiemr": "05:30"}, {"timer": "5am"}, {"timer": "05:30\nExecStart=x"}, {"label": 'a" b="c'},
                    {"timezone": "x\ny"}, {"keep_backups": 0}, {"keep_backups": "3"}, {"keep_backups": True},
                    {"keep_free_gb": -1}, {"keep_free_gb": True}, {"keep_free_gb": "20"}, {"keep_free_gb": float("nan")},
                    {"keep_free_gb": float("inf")}, {"prune": "false"}, {"timer": 530}, {"docs": "x\nExecStart=y"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                ip.use_settings({"settings": bad}, "box")


class Install(KeepSettings):
    """On paths of its own. The real systemd's part is a run by hand: see tests/drill.py for the rest."""

    def setUp(self):
        super().setUp()
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="ip-install."))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.conf, self.ran, self.fails = self.tmp / "lib" / "image_patch.json", [], ()
        for name, value in (("CONF", str(self.conf)), ("HERE", str(self.tmp)), ("PROGRAM", str(self.tmp / "image-patch")),
                            ("UNITS", str(self.tmp)), ("run", self.run_fake)):
            p = mock.patch.object(ip, name, value)
            p.start()
            self.addCleanup(p.stop)
        (self.tmp / "image_patch.json").write_text('{"hosts": {}, "settings": {"timer": "04:10"}}', encoding="utf-8")

    def run_fake(self, cmd, *_, **__):
        self.ran.append(cmd)
        return (1 if any(w in cmd for w in self.fails) else 0), "", "no"

    def install(self, *a):
        with contextlib.redirect_stdout(io.StringIO()) as said:
            code = ip.install("box", *a)
        return code, said.getvalue()

    def test_a_first_install_then_an_update_keeps_the_installed_list(self):
        self.assertEqual(self.install()[0], 0)
        self.assertIn("OnCalendar=*-*-* 04:10:00\n", (self.tmp / "image-patch.timer").read_text(encoding="utf-8"))
        mine = '{"hosts": {"box": {}}}'
        self.conf.write_text(mine, encoding="utf-8")
        self.assertEqual(self.install()[0], 0)
        self.assertEqual(self.conf.read_text(encoding="utf-8"), mine)
        self.assertEqual(self.install(str(self.tmp / "image_patch.json"))[0], 0)          # asked for by name
        self.assertIn("04:10", self.conf.read_text(encoding="utf-8"))

    def test_nothing_is_replaced_by_a_bad_list_or_time(self):
        self.fails = ("calendar",)
        self.assertEqual(self.install()[0], 3)
        (self.tmp / "image_patch.json").write_text("[]", encoding="utf-8")
        self.fails = ()
        self.assertEqual(self.install()[0], 3)
        self.assertEqual([p.name for p in self.tmp.iterdir()], ["image_patch.json"])

    def test_the_list_is_in_place_before_the_program(self):
        """Cut off in between, the new program would run on the old list, and with the default label."""
        real, order = os.replace, []
        with mock.patch.object(ip.os, "replace", lambda a, b: (order.append(b), real(a, b))):
            self.assertEqual(self.install()[0], 0)
        self.assertEqual(order, [ip.CONF, ip.PROGRAM])

    def test_systemd_saying_no_is_a_failure(self):
        for word in ("daemon-reload", "enable", "restart"):
            self.fails = (word,)
            code, said = self.install()
            self.assertEqual(code, 3, word)
            self.assertIn("failed: no", said)


class Tidy(Case):
    """A nightly rebuild leaves untagged images and build cache behind: 42 GB of it in a month, on one host."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(ip, "PRUNE", True)
        p.start()
        self.addCleanup(p.stop)

    def test_it_prunes_nothing_unless_told_to(self):
        with mock.patch.object(ip, "PRUNE", False):
            ip.tidy()
        self.assertEqual(self.d.calls, [])

    def test_it_prunes_untagged_images_then_old_build_cache_then_down_to_10_gb_and_says_what_it_freed(self):
        ip.tidy()
        prunes = [c for c in self.d.calls if c[2:3] == ["prune"]]
        self.assertEqual(prunes, [["docker", "image", "prune", "-f"],
                                  ["docker", "builder", "prune", "-f", "--filter", "until=168h"],
                                  ["docker", "builder", "prune", "-f", "--max-used-space", "10gb"]])
        self.assertEqual(self.out, ["image prune: freed 7.098GB", "builder prune --filter until=168h: freed 7.783GB",
                                    "builder prune --max-used-space 10gb: freed 7.783GB"])

    def test_never_all_images_only_untagged_ones(self):
        # -a would delete every image no container runs this minute: local-only builds and the -previous rollbacks
        for cmd in ip.TIDY:
            self.assertNotIn("-a", cmd)
            self.assertNotIn("--all", cmd)

    def test_a_failed_prune_is_logged_and_the_others_still_run(self):
        def failing(cmd, timeout=900, cwd=None):
            self.d.calls.append(cmd)
            return (1, "", "Error response from daemon: a prune operation is already running") if cmd[1] == "image" \
                else (0, "Total:\t0B\n", "")
        with mock.patch.object(ip, "run", failing):
            ip.tidy()
        self.assertEqual(len(self.d.calls), 3)
        self.assertIn("image prune failed: Error response from daemon", self.out[0])
        self.assertEqual(self.out[1], "builder prune --filter until=168h: freed 0B")


if __name__ == "__main__":
    unittest.main()
