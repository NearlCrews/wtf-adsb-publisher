# Host backup and retention templates

The templates in `deploy/host/templates` preserve a Linux host deployment's
weekly backup, recovery, retention, observer, and test scripts without including its
private paths. They are a starting point for a host with the same Compose
service names, source checkout layout, Tailscale-connected Ghost host, and
publisher job configuration. Review and adapt them for the actual deployment;
rendering them does not install, enable, or start anything.

Create a private JSON settings file owned by the operator with mode 0600. Each
path must be absolute and contain only letters, numbers, underscores, periods,
hyphens, and slashes, without spaces or parent-directory components. Names must
be lowercase and contain no shell metacharacters. An example shape is:

```json
{
  "engine_root": "/srv/aircraft/engine",
  "publisher_root": "/srv/aircraft/publisher",
  "host_root": "/srv/compose/adsb",
  "systemd_root": "/srv/compose/systemd",
  "remote_ssh": "/srv/secure/website-ssh",
  "flightaware_key": "/srv/secure/flightaware-key",
  "user_units": "/srv/user-units",
  "user": "adsb",
  "ssh_user": "deploy",
  "peer_hint": "adsb-site"
}
```

`remote_ssh` identifies a private directory with `id_ed25519` and
`known_hosts`, and `flightaware_key` is a path to an existing key file. The
renderer reads neither key. `peer_hint` must identify exactly one online
Tailscale peer whose SSH host key is pinned in that `known_hosts` file. The
templates assume the operator's primary group has the same name as `user` and
that the publisher virtual environment is at `publisher_root/.venv`.

Render into a new directory outside the checkout, then inspect the scripts,
units, and tests there:

```sh
python tools/render_host_maintenance.py --settings /private/host-maintenance.json --destination /private/rendered-host-maintenance
```

The output directory and its files are private because they contain local
paths. Integrate the scripts and units with the host's own unit installer,
verify the unit files and tests, and keep the retention timer disabled until
the live engine and publisher images support retained feed suffixes and have
been verified. The retention image pin is an operator-controlled private file;
it must be updated only after those exact images pass deployment checks.

`make image` and `make image-check` check the default private publisher job
configuration before rebuilding their image tag. If that tag is the image used
by scheduled jobs, the build keeps a separate `runtime-` tag containing the
full image ID and holds the maintenance lock through the build. This prevents
Docker from removing the active image when the build tag moves. For a job
configuration outside the default location, pass its path explicitly:

```sh
python3 tools/build_publisher_image.py --image wtf-adsb-publisher:local --jobs-config /private/container/jobs.json
```

Direct `docker build` commands bypass this protection. Retain runtime tags
until the corresponding image is no longer selected or needed for rollback.

## Optional NAS mirror verification

A write-only rsync destination can compare a completed coordinated bundle
without retrieving it. The rendered `scripts/wtf_adsb_verify_nas.py` performs
a read-only checksum comparison of the local backup tree, Ghost and site
archives, image archive, and receipt. It also checks the modes expected after
the mirror's owner-read/write and owner-directory-access adjustments. It holds
the maintenance lock while it checks the latest completed bundle, and fails if
a newer bundle is incomplete or the latest bundle is over ten days old. It does
not compare ownership, directory timestamps, hard-link relationships, or
remote-only files. A successful comparison does not prove an independent
restore or an S3 upload.

The optional weekly NAS synchronization runs after the host mirror and before
the read-only verification. It selects the same latest completed bundle,
creates its directory structure, transfers only that bundle without deleting
remote files, and checks it with the same checksum comparison. It uses both the
maintenance lock and `/run/ear-nas-backup.lock` so it cannot overlap the host
mirror. A missing or unsafe lock, an incomplete newer bundle, a failed transfer,
or a differing checksum fails the service. Synchronization does not prove that
the NAS uploaded the bundle to S3 or that it can be restored independently.

If installing the rendered service as root, install its script as a root-owned
executable at `/usr/local/sbin/wtf-adsb-verify-nas`, and create the root-owned
mode-0600 `/etc/wtf-adsb-nas-verify.env` with `WTF_ADSB_NAS_DEST` set to an
existing write-only rsync destination in `user@host:` form and
`WTF_ADSB_NAS_KEY` set to its absolute root-owned private SSH identity. Review
the timer so it runs after both the coordinated backup and the host mirror.
The SSH host key must already be trusted by root. Install and enable the
rendered verification and synchronization services and timers through the
host's normal unit installer. Review their schedule alongside the NAS upload
schedule; a synchronization after an upload will not be included until a later
upload. The [reference installer patch](../deploy/host/nas-verifier-installer.patch) shows
how this host installs a root-owned script and its units; review and adapt it to
the actual installer. The rendered observer adds a metric and uses its existing
local notification path when either optional service fails or its status cannot
be read. Configure a separately verified alert channel for unattended hosts.

### Avoid copying duplicate restore drills

The optional `wtf_adsb_nas_backup_filters.py` helper examines up to the four
newest coordinated backup directories. It rechecks their primary local trees
and static-site archives against their receipts, and verifies that both restore
drills still match the primary data. For
bundles that pass, it emits rsync rules that omit the two reproduced restore
drill directories while protecting any copies already on the mirror. The
primary bundle, archives, and receipt continue to be copied. When a snapshot is
removed locally, these rules no longer protect its old mirror directory, so the
host mirror's existing retention behavior still applies. Incomplete, changed,
or oversized bundles keep the normal full-copy behavior. Verification is
limited to 100,000 entries and 16 GiB for each local tree and each local drill,
plus a 2 GiB site archive and drill. Older bundles outside the four-bundle
limit are copied normally.

The [host backup patch](../deploy/host/nas-host-backup-filters.patch) shows how
this host invokes the root-owned helper and falls back to copying everything if
the helper fails. Install the rendered helper at
`/usr/local/sbin/wtf-adsb-nas-backup-filters` and adapt the patch to the actual
host backup script. Verification reads both the primary and drill data in full
and adds disk I/O to each host backup. This optimization does not verify an
offsite restore or remove any retained backup by itself.

## Optional ultrafeeder shutdown wrapper

For a receiver image whose `telegraf` s6 service uses
`/etc/s6-overlay/scripts/telegraf`, the rendered
`scripts/ultrafeeder-telegraf-run` forwards shutdown to Telegraf while retaining
the image's original service script. Review the image and mount the wrapper
read-only at `/etc/s6-overlay/s6-rc.d/telegraf/run` in the `ultrafeeder`
service. Set a suitable Compose `stop_grace_period`, then verify both receiver
health and the Telegraf metrics endpoint after recreating the container.
The [example override](../deploy/host/ultrafeeder-compose.override.example.yaml)
shows the mount and grace period for a wrapper installed under `host_root`.

The rendered `scripts/check-ultrafeeder-image` accepts one immutable image ID
and runs `tests/test_ultrafeeder_shutdown.py` against that image without network
or radio devices. It checks the image's original service entry point, startup
and pipeline shutdown, the real Telegraf process under s6, and full-container
shutdown. Wire this check into the host's image updater before it applies a
changed receiver image. The updater must recheck the selected image after the
test and verify the running image or platform manifest afterward, with rollback
on mismatch. A [reference updater patch](../deploy/host/ultrafeeder-updater.patch)
shows this integration for the host updater used with these templates; review
and adapt it to the actual updater. The rendered
`tests/test_ultrafeeder_preflight.py` exercises the updater against fake Docker
responses, including preflight failure, image changes, and rollback. Rendering
does not alter the updater or Compose configuration.

The [reference health-inspection patch](../deploy/host/compose-updater-health.patch)
also fixes inspection of containers without health checks in the earlier host
updater. It precedes the receiver preflight patch when applied to that version.

The local bundle tools and their boundaries are described in
[operations](operations.md#offline-local-state-bundle). These templates do not
make backups off-host, discover every possible consumer, or perform privacy
erasure. A complete deployment still needs an independent backup location and
an explicit inventory of every consumer and retained copy.
