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
