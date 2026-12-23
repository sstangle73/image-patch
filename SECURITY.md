# Security

## Reporting a vulnerability

Please report a security problem privately, not in a public issue. This project lives on [GitLab](https://gitlab.com/sstangle73/image-patch) and is mirrored to GitHub, and either route works:
- **[Report a vulnerability](https://github.com/sstangle73/image-patch/security/advisories/new)** on the GitHub mirror's *Security* tab, or
- a [GitLab issue](https://gitlab.com/sstangle73/image-patch/-/issues/new) marked **confidential**. Only you and the project's members can see it, and today that's the maintainer alone.

Say what you can of:
- the version or commit, and your Docker version;
- how to reproduce it, or a proof of concept;
- what someone could do with it.

## What happens next

- You'll hear back within 7 days.
- Once it's confirmed, it gets fixed and the fix is described in the release, crediting you unless you'd rather not be named.
- Please keep it private until a fix is out, or for 90 days after your report, whichever comes first.

This is a one-person project, and reports aren't paid.

## Supported versions

Only the latest `main` gets fixes.

## What's in scope

image-patch runs as root on a Docker host. These matter most:
- anything that lets a container, an image or an image's metadata run a command on the host through image-patch;
- a database password or a backup that someone other than root can read (backups are root's alone);
- a way to make it read or copy a file outside the paths in the list;
- a way to make it start a release on a database with no good backup, or put old code on a changed one.

Out of scope: what a listed image does inside its own container (you chose the publisher), and anyone who can already write the list, which is root's.
