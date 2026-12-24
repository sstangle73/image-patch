# image-patch

Keeps the Docker Compose apps on your server up to date, checks that each one still works afterwards, and puts the old version back when it doesn't.

> **Early version.** It runs every night on its author's five Docker hosts (about 65 containers) and nowhere else yet. Try it on something you can afford to break, keep your own backups, and read [What it can't do](#what-it-cant-do) first.

[Watchtower](https://github.com/containrrr/watchtower) and its forks pull a new image, recreate the container and move on. That's fine until a release is broken, or changes your database and then fails. image-patch does the same job with the parts around it:

- **It checks.** After an update the container must be running, stay up, pass its own health check if it has one, and answer any address you list. (An image whose check allows itself more than 15 minutes to start passes by staying up that long, so give that one an address too.) If it doesn't, the old image goes back, and that release is never tried again. The next one is.
- **It respects databases.** An app that changes its database on a new release is backed up first (SQLite, Postgres or MongoDB), and the backup is read back before anything starts. No good backup, no update. If the new release fails, it's left alone and you're told, because old code on a changed database is how data gets lost.
- **It patches between releases.** Publishers can take weeks to rebuild an image after Debian or Alpine fixes a hole. image-patch can add those fixes itself every night, and drops its extra layer once the publisher catches up.
- **It says what it doesn't cover.** A container that isn't on its list is named, and can fail the run, so a forgotten app isn't silently never updated.
- **It survives being interrupted.** A run cut off halfway is put right by the next one.

It's one Python file with no dependencies, run by a systemd timer. No container needs the Docker socket.

## What you need

- Linux with systemd, Python 3.9 or newer, and root (`sudo` below).
- Docker with the **containerd image store** (the default on new installs since Docker 29; `docker info` shows `driver-type: io.containerd.snapshotter.v1`). On the older store it stops and says so.
- The compose plugin (`docker compose version` answers), and containers started with it. Anything else is left alone.
- Only one updater per container: turn Watchtower off for the ones you move.

## Start with one app

The example is a [Kiwix](https://github.com/kiwix/kiwix-tools) page you already run: a container named `kiwix`, on the image `ghcr.io/kiwix/kiwix-serve:latest`, answering on port 8084. Put your own app's container name, image and address in their places. Pick one with no database.

1. **Get it and write a list.** `myhost` must be the machine's short hostname (`hostname -s`).

   ```bash
   git clone https://gitlab.com/sstangle73/image-patch && cd image-patch
   cat > image_patch.json <<EOF
   {
    "hosts": {
     "$(hostname -s)": {
      "ghcr.io/kiwix/kiwix-serve:latest": {
       "containers": ["kiwix"],
       "layer": false,
       "probes": {"kiwix": [{"url": "http://127.0.0.1:8084/"}]}
      }
     }
    }
   }
   EOF
   sudo python3 image_patch.py --install
   ```

   This puts the program in `/usr/local/sbin/image-patch`, the list in `/usr/local/lib/image-patch/image_patch.json`, and starts a timer for 05:30. **From here on the installed list is the one that counts:** edit that one. To update the program later, `git pull` and run `--install` again: it keeps your list, unless you name another with `--config`.

2. **Make the first image.** This touches no container, and it uses the release you already run:

   ```bash
   sudo image-patch --build-only ghcr.io/kiwix/kiwix-serve:latest
   ```

3. **Point the compose file at it.** The name is the same with `patched/` in front:

   ```yaml
   services:
     kiwix:
       image: patched/ghcr.io/kiwix/kiwix-serve:latest
       pull_policy: never        # no registry has this name
   ```

   Then `docker compose up -d`, and `sudo image-patch --check`.

4. **See the way back work.** This swaps the app's image for a broken copy, which must fail the checks and be replaced. It takes a few minutes, and the app is down for most of them:

   ```bash
   sudo image-patch --rehearse kiwix
   ```

5. **Run a night now:** `sudo systemctl start image-patch`, then read `/var/log/image-patch.log`.

Add the rest a few at a time, and the ones with databases last.

## The list

[`image_patch.example.json`](image_patch.example.json) has an example of each kind. Under `hosts`, each machine has its images, written as in a compose file but without `docker.io/`. An image's entry is a list of container names, or an object:

| Key | Meaning |
|---|---|
| `containers` | the containers that run it (required) |
| `layer` | `false`: the publisher's image exactly as it is. The default, `true`, adds the distribution's own updates every night (`apk` or `apt-get upgrade`) |
| `python` | an app's own Python packages to raise to a fixed version when the image has an older one: `{"interpreter": "/venv/bin/python", "packages": {"brotli": "1.2.1"}}`. For a known hole the publisher hasn't rebuilt for: the nightly `apt`/`apk` upgrade can't reach these. Its other packages aren't touched, so check that the app accepts that version. Once the publisher's own copy is as new, nothing is changed |
| `database` | what to back up before a new release: `{"sqlite": ["/path/on/the/host.db"]}` (the real file: a link is refused), `{"postgres": {"container": "...", "db": "..."}}` or `{"mongo": {"container": "..."}}`. The Postgres and MongoDB logins are read from the usual variables inside the container |
| `wait` | how long to wait for a release that changes the database, in seconds (1800) |
| `probes` | checks from outside, per container: `{"url": "...", "expect": "text", "status": [200, 401]}`, `{"cmd": ["..."]}` or `{"container": "an app that uses this one"}` |
| `group` | images with the same word are updated and judged together |
| `game` | `true`: a stopped container is updated and stays stopped, a running one is left alone, and the image you last played on is kept |
| `keep_previous` | `false`: no spare copy of the old image once the new one has passed, for very big ones |

**Coverage:** under `coverage`, name each machine's other containers and what updates them. `"mode": "report"` only logs the ones nobody named; `"enforce"` makes the run fail.

**The list can hold secrets** (a login in a probe's address, for example), so only root can read the installed one. Look after your own copy the same way.

**Settings** (all optional), under `settings`:

| Key | Default | Meaning |
|---|---|---|
| `timer`, `timezone` | `05:30`, the machine's own | when it runs. Pick a time after the machine's automatic reboots. Run `--install` again after changing it |
| `keep_free_gb` | `20` | an update that could leave less than this free isn't started |
| `keep_backups` | `3` | database backups kept per app |
| `prune` | `false` | after each run, delete **every** untagged image no container uses, all build cache over a week old, and then the least used until 10 GB is left. That's the whole machine's, not just its own. Without it, clean up yourself now and then |
| `label` | `io.image-patch` | the prefix of the labels on its images (`.upstream`, `.digest`), which say what each one really is |
| `runbook`, `docs` | this README | what a failure's log line and the systemd unit point to |
| `autoheal` | `/usr/local/sbin/docker-autoheal` | see [Unhealthy containers](#unhealthy-containers) |
| `hosts` | | the same keys again for one machine: `{"myhost": {"timer": "03:50"}}` |

## Commands

| Command | What it does |
|---|---|
| `image-patch` | the nightly run |
| `image-patch --plan` | what each image runs now. Changes nothing |
| `image-patch --check` | each container's checks. Changes nothing |
| `image-patch --coverage` | the containers nothing updates. Changes nothing |
| `image-patch --build-only IMAGE ...` | makes `patched/IMAGE` before you switch a container to it |
| `image-patch --backup IMAGE` | backs up its database now, as a new release would |
| `image-patch --rehearse NAME` | proves the way back on one container |
| `image-patch --seed` | on a new or rebuilt machine, fetches every image on the list that isn't there, before the apps first start |
| `image-patch --install [--config FILE]` | installs or updates the program, the list and the timer |

**When it fails,** the systemd unit fails, so point whatever watches your units at `image-patch.service`. The log is `/var/log/image-patch.log`.

| Exit | Meaning |
|---|---|
| 0 | all fine, or nothing new |
| 1 | a new version failed and the old one is back and working |
| 2 | still failing on the old version too |
| 3 | something was wrong before any change, so it wasn't touched |
| 4 | a listed container isn't on its `patched/` image yet |
| 5 | another run, or the system's package manager, was busy |
| 6 | an image couldn't be pulled |
| 7 | an app failed on a release that may have changed its database, and was left there |
| 8 | a container isn't covered (`enforce`) |

## Changing a tag

To go from `app:v3` to `app:v4`, change the tag in the list, then:

```bash
sudo image-patch --build-only app:v4     # backs up the app's database, then makes patched/app:v4
```

Straight after that, change the compose file to `patched/app:v4`, run `docker compose up -d`, and then `sudo image-patch --check`. Until a nightly run finds the app well, it stays protected: if it's failing, nothing touches it, and the run fails with the backup and the old tag named. Images in one `group` go on the same `--build-only` line.

A new major version of Postgres itself needs its own dump and restore, which this doesn't do.

## Going back after a failed database update

Exit 7 means a person decides. The log line names the app, its backup and its last good version.

1. **Look first.** A slow migration can finish late. If the app gets well, the next run sees it and carries on. Going back loses whatever was added since the update.
2. **Stop the app's containers** (`docker compose stop <service>`), but leave a Postgres or MongoDB container running. Check that they stay stopped.
3. **Put the backup back.** It's in `/var/lib/image-patch/backups/<app>/<date-time>/`.
   - *SQLite:* move the live file and its `-wal` and `-shm` files aside, then `sudo cp -p` the backup into its place. A leftover `-wal` would corrupt it. The backup carries the owner and permissions the live file had; check with `ls -l` that they match the file you moved aside.
   - *Postgres:* `sudo cat <folder>/<db>.dump | docker exec -i <container> pg_restore -U <user> -d postgres --create --clean --if-exists --exit-on-error`. The `-d postgres` is right: it drops the app's database and makes it again. Restoring into the changed database would leave the new release's tables behind.
   - *MongoDB:* the backup holds every database on that server, so stop everything else that uses it too. Drop the app's database first, because `mongorestore --drop` alone leaves behind any collection the new release added. Then restore just that one (`<db>` is its name):

     ```bash
     docker exec -it <container> sh -c 'mongosh -u "$MONGO_INITDB_ROOT_USERNAME" --authenticationDatabase admin <db> --eval "db.dropDatabase()"'
     docker cp <folder>/mongo.archive.gz <container>:/tmp/restore.gz
     docker exec -it <container> sh -c 'mongorestore -u "$MONGO_INITDB_ROOT_USERNAME" --authenticationDatabase admin --archive=/tmp/restore.gz --gzip --nsInclude="<db>.*"; rm /tmp/restore.gz'
     ```

     Both ask for the password. Leave out `-u` and `--authenticationDatabase` if yours has no login.
4. **Put the old image back:** `sudo docker tag patched/<image>-previous patched/<image>` (`patched/x/y:latest-previous`, for example). If you had changed the tag by hand, put the old tag back in the compose file and the list instead.
5. **Start it** with `docker compose up -d <service>`, and look with `sudo image-patch --check`.

The next run sees that the app is off the failed release, won't try that one again, and takes the one after it. Practise this once, on a copy, before you need it.

## Unhealthy containers

If something on your machine restarts unhealthy containers (autoheal, for example), it could cut a database migration short. While image-patch waits for such an app, or has left it alone, there's a file with the container's name in `/var/lib/image-patch/hold/`. Make your restarter skip those names. Only the script named by the `autoheal` setting is checked for this: if it exists and doesn't mention that folder, database updates are refused. Any other restarter is yours to arrange.

## What it can't do

- Notice a release that passes its checks and goes wrong later. The better your `probes`, the less gets through.
- Undo a database change by itself. That's on purpose.
- Back up anything but the databases you list. Uploads, media and config files are yours to back up.
- Follow a new major version when you pin one (`app:v3`): see [Changing a tag](#changing-a-tag).
- Update apps that weren't started with Docker Compose, or run without root.

## Tests

```bash
python -m unittest discover tests        # on a Docker made of Python; no Docker needed
sudo python3 tests/drill.py              # real failures on a real Docker, with throwaway containers
```

## Security

It runs as root and runs the images you list, so list only publishers you trust. Found a problem? Please report it privately: see [SECURITY.md](SECURITY.md).

## License

MIT, see [LICENSE](LICENSE).

## Support

This is free and staying that way. If it's useful to you, you can [buy me a coffee](https://buymeacoffee.com/stevenstorie).

Questions, bugs and merge requests go to [GitLab](https://gitlab.com/sstangle73/image-patch/-/issues); the GitHub copy is a mirror.

Built by [Steven Storie](https://gitlab.com/sstangle73), with Claude.
