# Publisher operations

Use the [Docker image and job runner](docker.md) for scheduled deployment. The
maintenance commands below use the source checkout and environment described in
[setup](../DEVELOPMENT.md#development-setup). Deployment credentials and state stay
in `.private/` or another protected directory. Administration, SSH, and publishing
traffic use a private network; generated pages contain no private hostnames or receiver
coordinates.

## Command environment

After installing dependencies, set the same Python and Node paths used by the
services before running maintenance commands from the checkout:

```sh
export PATH="$PWD/.venv/bin:$PWD/tools/ghost-theme/node_modules/node/bin:$PATH"
```

## Configuration and state

Copy [publisher.json](../examples/publisher.json) into a private configuration
file. JSON paths are literal; use absolute paths when invoking services.

| Setting | Purpose |
| --- | --- |
| `state_dir` | Article ledger, receipts, snapshots, research, status, and caches. |
| `inbox_database` | Durable imported engine evidence and receipt cursor. |
| `budget_database` | Existing publisher spending and uncertain reservations. |
| `contact_email` | Optional public contact address, such as `contact@example.com`: a plain address with no name or angle brackets. The footer and the Organization structured data show it only when set. |
| `feed_directory` | Read-only delivered engine manifest and immutable batches. |
| `live_since` | Retained publication observation boundary. |
| `max_feed_age_seconds` | Freshness bound for new live publication. |
| `allow_replay_publication` | Explicit opt-in for historical replay; false by default. |
| `extension_schemas` | Reviewed, digest-pinned local enrichment schemas. |
| `ghost_origin`, `ghost_key_file` | Private Ghost Admin API origin and key file. |
| `weekly_key_file` | API key used by paid writing/research. |
| `preview_ssh_host` | Private SSH destination for the checked static release. |
| `private_terms_file` | Absolute path to a mode 0600 file with one regular expression on one line: names, users, and hosts no public text may contain. The file must not be empty, and the expression must not match the empty string. |
| `private_terms` | Literal strings refused in public text, alongside the file, by the Python checks and `verify-live.mjs --config`; the Node build checks read only the file. |
| `production` | Production release checks; false still permits Ghost writes in a real pass. |
| `reference_dir` | Optional absolute path of the operator-supplied reference files. The publisher passes it to the tools it starts as `WTF_ADSB_REFERENCE_DIR`. Without it, the built-in rules apply; see [reference data](../src/wtf_adsb_publisher/data/README.md#reference-data). |
| `site_origin` | Public site origin, such as `https://example.com`: lower case, with no port, path, or trailing slash. Required when `production` is true; otherwise `https://example.com`. |
| `site_name` | The site's name in page titles, the header and footer, the error pages, the About page, and the social images: one line of up to 60 characters. Required when `production` is true; otherwise "ADS-B findings". |
| `site_tagline` | Optional home page heading, one line of up to 120 characters. Without it, the theme's own heading applies. |
| `site_description` | Optional line under the home heading, in the footer, and in the home page's meta description and feed: one line of up to 160 characters. Without it, "Unusual aircraft and odd ADS-B readings from one receiver". |
| `about_file` | Optional absolute path to a Markdown file, which may hold HTML blocks, of 1 to 65536 bytes of UTF-8 text. Its text replaces the About page's generic introduction; the sections on writing, credits, and maps stay. A path to `/dev/null` counts as unset. |
| `support_link` | Optional support or donation link, `{"url": "https://...", "label": "..."}`. The header, the footer, and the About page show it only when it is set. The address is `https://` with a lower-case host name and no port; the label is up to 40 characters. |
| `author_name` | Optional name on the author page and story bylines, up to 60 characters with at least one letter or digit. Its lower-case, hyphenated form is the author page's address. Without it, "the site". |
| `plugins` | Optional selections for the six [plugin roles](plugins.md). |

The example's `private_terms_file` value is a placeholder. Point it at a file
the publisher can read, or delete the key. In the container, set
`PUBLISHER_PRIVATE_TERMS_FILE` in `compose.env` to the host file, and set the
key to `/config/private-terms.txt`, where the template mounts it. The
built-in patterns (Tailscale names and addresses, auth and API keys, the private
directory, and receiver field names) apply whether or not either key is set.
The publisher passes the file to the theme tools it starts as
`PRIVATE_TERMS_FILE`. Both Python and JavaScript compile its expression, so use
syntax they share: no `(?P<name>...)`, `(?>...)`, `(?#...)`, `\A`, or `\Z`,
and no global flag such as `(?i)`, since matching already ignores case. To add
no terms of your own, delete the key rather than leave the file empty.

Canonical links, sitemaps, the RSS feed, structured data, and the absolute links
in owned article blocks all name `site_origin`, so it must match the `url` in
Ghost's configuration. Outside requests (Planespotters, Wikimedia, and map
tiles) name `<site_origin>/about/` in their User-Agent. The
publisher passes the origin to the tools it starts as `SITE_ORIGIN`, and a
production build without it stops. `ghost_origin` is a separate setting: the
private Admin API address. The publisher passes `contact_email` to the
theme build as `SITE_CONTACT_EMAIL`. A Ghost-rendered site reads the theme's
own "Contact email" setting instead, so set the same address there in Ghost
Admin. The site's identity travels the same way: `site_name`, `site_tagline`,
`support_link`, and `author_name` reach the theme build as `SITE_NAME`,
`SITE_TAGLINE`, `SITE_SUPPORT_URL` and `SITE_SUPPORT_LABEL`, and `SITE_AUTHOR`,
and a production build without a name stops. `site_description` and
`about_file` reach it as `SITE_DESCRIPTION` and `SITE_ABOUT_FILE`. A
Ghost-rendered site shows Ghost's own site title and staff user and the theme's
"Site tagline", "Publication description", "Support url", and "Support label"
settings, so set the same values in Ghost Admin, and write its About page there.
The readership summary (`tools/site_stats.py`) runs on the web host without
`publisher.json`, so its systemd unit sets `SITE_ORIGIN` itself.

The About file uses a small part of Markdown: paragraphs, `#` headings (one or
two marks make a section heading and more a subsection), `-` and numbered
lists, links, `**bold**`, `*italic*`, and `` `code` ``. A block that starts
with `<` passes through as HTML. As on every page, the release checks refuse
private terms and anything loaded from another site, such as an image or a
script. In the container, set `PUBLISHER_ABOUT_FILE` in
`compose.env` to the host file and `about_file` to `/config/about.md`, where the
template mounts it; with no file, the template mounts `/dev/null` there, which
counts as unset. A later modification time than the page's own date becomes
its sitemap date.

Keep state mode 0700 and credentials mode 0600. The maintenance commands set a
private umask for newly created directories. Status reads require an existing
inbox. Runtime writers refuse a missing or uninitialized spending database;
restore the correct budget path and history instead of creating a replacement
at zero. Explicit `init` is for a new deployment; use [migration](migration.md)
for existing spending and publication history.

## Inbox checkpoints

An inbox checkpoint is a private, consistent SQLite backup of an already
imported stream. Create it only after a successful complete import, with enough
space for another inbox copy. Its directory must not already exist:

```sh
wtf-adsb-publisher checkpoint-inbox --database /private/state/inbox.sqlite3 --feed /private/feed --output /private/checkpoints/inbox-001
```

The command serializes with inbox imports, includes committed SQLite WAL data,
and checks the stream, generation, cursor, retained batch hashes, and database
integrity. It writes the receipt after the database is durable. Keep the entire
directory private: it contains aircraft evidence. The checksum detects
accidental changes, not a malicious change to both the database and receipt.
Only use checkpoints from trusted private storage. A SQLite backup can retain
bytes from earlier revisions or deletions, so it is not a privacy purge or a
sanitized archive. Include checkpoints in any coordinated erasure procedure.

With the writer stopped, restore into a **new** database path, then import the
retained feed as normal:

```sh
wtf-adsb-publisher restore-inbox --checkpoint /private/checkpoints/inbox-001 --feed /private/feed --database /private/recovery/inbox.sqlite3
wtf-adsb-publisher ingest --feed /private/feed --database /private/recovery/inbox.sqlite3
```

The restored inbox starts with readiness and completeness disabled, even when
the checkpoint was healthy. It becomes ready only after a successful import
checks and catches up with the current feed. The destination is published only
after that initial hold is durable. An old or rolled-back feed can still omit
newer retractions; independently verify its current head before restoring service.
This does not remove private evidence from the restored file or older backups.
An interrupted restore can leave a private `.inbox-restore-*` staging file;
include it when inventorying retained copies.

The feed must have the same stream and generation, and its retained range must
reach the checkpoint cursor without a gap. A synthetic checkpoint requires
`--allow-synthetic` on both commands, for offline tests only. Recovery refuses
an existing destination; investigate any partial destination after a failed
restore before choosing another. Restoring an inbox does not restore the ledger,
budget, job receipts, Ghost, or the static site. Those need a coordinated
backup and reconciliation. Never replace a running production inbox.

## Offline local state bundle

`tools/backup_local_state.py` captures a stopped engine, its delivered feed,
the publisher state directory, an inbox checkpoint, and any explicitly named
additional directories. It checks the engine and inbox locks, producer and
consumer identities and cursors, every retained batch, the ledger, and the
checkpoint. It writes a private inventory after the copied files are durable.
The `inspect` command rechecks the inventory and cross-project state; `restore`
copies the bundle into a new directory and repeats those checks. SQLite WAL
inspection uses a temporary copy so that verifying a backup does not alter it.
An engine change that has not yet been delivered remains in its outbox and can
be delivered after restoration; the recorded feed and delivery cursor must agree.

Both projects' Python packages must be available. Fence and drain all
publisher workers, stop the engine, and create a checkpoint before capture.
Supply all other local state, job receipts, and configuration directories with
`--extra NAME DIRECTORY`. For example:

```sh
python tools/backup_local_state.py capture --engine /private/engine-state --feed /private/feed --publisher /private/publisher-state --inbox /private/publisher-state/inbox.sqlite3 --checkpoint /private/checkpoints/inbox-001 --output-name files --extra artifacts /private/artifacts --destination /private/backups/local-001
python tools/backup_local_state.py inspect /private/backups/local-001
python tools/backup_local_state.py restore /private/backups/local-001 /private/restore-drill/local-001
```

The operator must also coordinate and restore Ghost, the published static site,
credentials, and any state not supplied as an extra directory. This bundle does
not establish that external writers are stopped, make a complete website
backup, authenticate its receipt, or erase private data. Retain it in trusted,
restricted storage and never restore over live state.

## Privacy retraction conflicts

Within one stream generation, an imported `privacy_removal` retraction remains
a tombstone. If a later revision attempts to change that event, the publisher
keeps the retraction, discards the later observation from its materialized
view, advances the sequence, and holds new publishing for reconciliation. This
also applies when both changes arrive in one batch. The hold survives reimport;
checkpoints refuse to certify the conflicted inbox. Trusted retractions remain
actionable while the feed is held. Older publisher versions do not enforce this
guard, and an operator must reconcile the source and every consumer before
changing generations or restoring older state.

This guard is not erasure: original feed batches, SQLite pages and sidecars,
publisher history, Ghost, static releases, backups, and external copies can
still contain the evidence. The current engine does not issue online privacy
retractions because it cannot erase those retained copies.

## Privacy exposure inventory

`tools/privacy_inventory.py` can help locate literal terms in explicitly named
private directories or files, including SQLite files and their retained bytes,
and nested gzip, bzip2, XZ, tar, and ZIP archives. Zstandard is supported on
Python 3.14 or newer; older runtimes flag it for investigation. Put a JSON array
of terms in a file owned by the operator with mode 0600, then choose a new
report path. Keep the case
directory outside the scanned roots so the inventory does not count its own
input as another retained copy:

```sh
python tools/privacy_inventory.py --terms /private/case/terms.json --root /private/engine-state --root /private/publisher-state --root /private/backups --output /private/case/inventory.json
```

The command prints counts only. The mode-0600 report contains private paths and
term numbers, without copying matching file contents. Paths can themselves
contain identifying terms. It recognizes common archive formats by filename or
file signature. Archive contents appear under `!`-separated display paths,
which are not separate filesystem paths. Literal `!` characters in names are
flagged as ambiguous. The report also flags unreadable files and directories,
links, duplicate archive member names, special or inconsistent archive entries,
unsupported archive formats, and archive limits for investigation.
The command still saves its private report when it finds unresolved entries,
then exits with status 2 so automation cannot mistake an incomplete scan for
a completed one. Matches alone do not change the exit status.
Scanning is limited to supplied roots and selected UTF-8 or UTF-16 forms. It
also looks for common JSON, HTML, URL-escaped, and Unicode-normalized forms,
but can miss other encoded, transformed, encrypted, remote, cached, or unlisted
copies. Matching is a discovery aid, not exhaustive Unicode case folding.
Archive contents are expanded into anonymous temporary files; filesystem blocks
may retain data after the files close. An inventory does not delete anything and
cannot prove erasure. A privacy request still needs coordinated removal and
verification across the producer,
publisher, Ghost, static releases, backups, and external copies.

## Stage an inbox for privacy removal

`tools/stage_privacy_inbox.py` creates a separate, held inbox copy for the
specified events. It copies a consistent SQLite snapshot into memory, removes
those events' materialized observations, and writes a compacted database. An
entire observation can include multiple findings or aircraft; verify the scope
before selecting it. Each selected event receives a locally staged privacy
tombstone and a durable publication hold. A private provenance table records
whether the source already contained a producer-issued privacy retraction; a
local staging action is not a producer-issued retraction. Unrelated records are
preserved.

The tool refuses unrecognized schema objects, source databases over 1 GiB, and
any copy where the supplied terms still match or the scan has unresolved
entries. The source inbox and its directory, the case directory, and the
destination directory must be owned by the operator and private. A previously
staged copy cannot be used as the source; list all selected events in one case.
The destination must be new, outside the source inbox directory, and free of the
case terms in its path. Paths cannot contain symbolic links or parent traversal,
and case JSON cannot contain duplicate object keys.

Create a mode-0600 JSON case file in a private directory with this shape, using
actual event IDs and terms for the case:

```json
{"event_ids":["00000000-0000-4000-8000-000000000002"],"terms":["synthetic-example"]}
```

Run the operator tool with the checkout's virtual environment:

```sh
.venv/bin/python tools/stage_privacy_inbox.py --source /private/state/inbox.sqlite3 --case /private/case/case.json --destination /private/staging/inbox.sqlite3
```

The tool prints counts only. Its output deliberately retains event UUIDs and
continuity metadata; if a supplied term matches those values, it refuses the
copy. It does not modify the source or manufacture a producer feed change. The
scan covers selected byte representations and cannot prove absence of
transformed or unlisted data. Do not install the staged copy as live state:
producer history, feed batches, the ledger, Ghost, static releases, other
consumers, backups, and external copies still need coordinated handling. The
source database and any previous backups remain unchanged. The operation may
create or update the inbox lock and SQLite shared-memory index. A failed or
interrupted stage can leave a private `.privacy-inbox-*` file, and temporary
files, SQLite memory, swap, or filesystem blocks may retain data. Include those
locations in the case review.
This tool is not a complete privacy erasure procedure.

## Stage a producer for privacy removal

`tools/stage_privacy_producer.py` creates a separate, held copy of a stopped
engine's core `engine.sqlite3`. It takes the same private case file used for
inbox staging. Under the producer's `engine.lock`, it removes the selected
events and their retained change history, preserves and resequences unrelated
changes, clears saved batches and artifacts, resets delivery cursors, and
assigns a new generation. It validates retained changes and their materialized
records, rejects dependencies on selected events, and scans the compacted copy
for case terms and selected event IDs. Unsupported schemas, incomplete history,
ambiguous dependencies, and unresolved scans stop the operation.

The source and destination directories must be private and owned by the
operator. The engine must be stopped, the destination must be new and outside
the source directory, and the source may be at most 16 GiB. The destination
filesystem needs free space of at least three times the source database size
plus 1 GiB. With the mode-0600 case file described above, run:

```sh
.venv/bin/python tools/stage_privacy_producer.py --source /private/engine-state/engine.sqlite3 --case /private/case/case.json --destination /private/staging/engine.sqlite3
```

The result includes a `privacy_staging` marker. A compatible current engine
refuses to start a marked database; older engines do not. Do not remove the
marker or install the copy as live state. This tool does not sanitize the input
journal or identity sidecars, rebuild or replace the feed, reconcile publisher
inboxes and ledgers, update Ghost or static releases, or erase backups and
external copies. The original database remains unchanged, although opening it
may create or update its SQLite shared-memory index. Temporary files, SQLite
journals, swap, and filesystem blocks can retain private data; an
interrupted operation can leave a private `.privacy-producer-*` directory.
The scan covers selected encodings and cannot prove complete erasure.

## Stage a replacement feed and inbox

`tools/stage_privacy_replacement.py` connects the held producer and inbox
staging copies. It also requires the stopped original producer database. Under
the producer and inbox locks, it checks every original change against the
inbox's imported change digest, verifies the held producer contains exactly
the unrelated history and state, and confirms the original inbox covers the
producer's full head. It stops on gaps, changed generations, divergent
observations, mismatched extension declarations, or privacy provenance that
does not match the producer history.

The tool rebuilds a feed for the new generation and imports it into a new
inbox. Its batch boundaries preserve the producer's stored representation so
the compatible engine can replay the same batches and append new changes. It
compares unrelated materialized observations and their relevant
extension schema declarations with the held inbox, preserves existing quarantine,
and conservatively quarantines extensions until their approved schemas are
supplied on a later import. It restores the explicitly local privacy tombstones
and their provenance. The manifest and inbox remain incomplete and held. The local
staging marker keeps inbox health incomplete on later imports and prevents a
checkpoint even if quarantine flags are cleared. Selected event IDs remain in
the local tombstones and provenance table; if a case term matches
them, staging refuses the result. Literal matches in unrelated identifiers or
checksum text also cause refusal and require review. A separate scan checks the
new feed for case terms and selected event IDs, but cannot prove complete erasure.
The engine revision used for the cross-project check is in
[compatible-engine.txt](../.github/compatible-engine.txt); update it when the
deployed engine changes.

First let the producer deliver and the inbox import the complete outbox, then
stop the engine and drain publishing. If new producer changes appear before the
stop, the history check refuses the replacement and the staging copies must be
recaptured. All three inputs must be private and owned by the operator. Use
the same case file for all staging steps, a new
private destination directory outside the input directories, and a filesystem
with free space of at least the staged producer size plus twice the staged
inbox size plus 1 GiB:

```sh
.venv/bin/python tools/stage_privacy_replacement.py --original-producer /private/engine-state/engine.sqlite3 --staged-producer /private/producer-staging/engine.sqlite3 --staged-inbox /private/inbox-staging/inbox.sqlite3 --case /private/case/case.json --destination /private/replacement
```

The new directory contains `feed/`, `inbox.sqlite3`, and a private receipt with
checksums for the feed manifest, staged producer, and rebuilt inbox. These
checksums detect accidental changes and do not authenticate their source. It
is published atomically without replacing an existing destination; this step
requires Linux `renameat2` support. A failure leaves the original inputs in
place. An interruption may leave a private `.privacy-replacement-*` directory,
and temporary files, SQLite journals, swap, and filesystem blocks may retain
private data. Opening the original producer may update its SQLite shared-memory
index; the staged inbox lock may be created.

Do not activate the replacement on its own. The producer's input journal and
identity sidecars, every other consumer, the publisher ledger, Ghost, static
releases, backups, and external copies still require coordinated handling. The
original producer and old feed still contain the evidence. This is not a
complete privacy erasure procedure.

## Stage a journal and identities for privacy removal

`tools/stage_privacy_journal.py` makes separately held copies of a stopped
engine's native journal and collection identity sidecar. It requires the
original producer, its held producer copy, and the same case file used for
producer staging. It verifies the held producer against the original and
traces selected event IDs through collection identities, encounter aliases,
and supersessions, and requires each selected event to trace to an active
matching journal finding. It refuses a selection that reaches another exported
event, an unselected address, an unknown finding, or an ambiguous replacement.
It does not infer consent to remove another aircraft's records.

Create a second mode-0600 JSON file in a private directory to explicitly scope
the removal to **all history** for the listed exact receiver addresses. Use
lowercase six-digit hexadecimal addresses; a leading `~` identifies the
distinct non-ICAO form. This synthetic example is not a live privacy case:

```json
{"scope":"all_history_for_addresses","addresses":["abcdef"]}
```

Fence publishing, stop the engine and every other journal writer, and stage the
producer first. Supply the configured pipeline and collection detector
instance names. The journal and identity databases must be inside the original
producer state directory; each source and its parent must be private and owned
by the operator. Use a new private destination outside all input directories:

```sh
.venv/bin/python tools/stage_privacy_journal.py --producer /private/engine-state/engine.sqlite3 --staged-producer /private/producer-staging/engine.sqlite3 --journal /private/engine-state/plugins/native/receiver/journal.sqlite3 --identity /private/engine-state/plugins/native/wtf_adsb-collection/identities.sqlite3 --pipeline native --detector wtf_adsb-collection --case /private/case/case.json --scope /private/case/scope.json --destination /private/journal-staging
```

Under the engine lock, the tool validates supported schemas and SQLite
integrity, checks for changes to source databases, and stages compacted copies.
It removes selected address rows and linked local event records, removes the
connected identity records, and drops the rebuildable baseline caches. Shared
coverage and provider cost accounting are retained. Unknown tables, changed
inputs, unsupported relationships, residual case terms or addresses, and
unresolved scans cause refusal. Each database is limited to 16 GiB; the
destination filesystem needs three times the combined journal and identity
size plus 1 GiB of free space. Additional row and relationship limits bound
the identity reconciliation; a larger case needs separate investigation.

The output directory contains `journal.sqlite3`, `identities.sqlite3`, and a
private receipt with checksums binding those copies to the held producer, the
case scope, and consistent snapshots of both source databases, including
committed WAL entries. The source snapshots allow a later cutover to reject
changes made after staging.
The checksums detect accidental changes and do not authenticate their source.
Both databases contain a `privacy_staging` hold table. A compatible current
engine refuses to collect from or project these copies; older versions do not.
Do not remove the holds or install the copies in live state. Linux
`renameat2` is required to publish the destination without replacement. An
interruption can leave a private `.privacy-journal-*` directory, and temporary
files, SQLite journals, swap, and filesystem blocks may retain data.

This is a staging aid, not a complete erasure. The scan covers selected byte
representations, and unrelated saved aggregates or norms can still reflect a
removed subject. Retained provider request and cache records can also contain
opaque keys derived from identifying queries, even when no literal term is
found. The original databases, input recordings, producer feed, other consumers,
publisher ledger, Ghost, static releases, backups, and external copies require
coordinated handling and independent verification.
Exclusions on built-in inputs do not cover third-party inputs or receiver-side
copies.

## Stage a saved-writing archive for privacy removal

`tools/stage_privacy_archive.py` prepares a held replacement for a viewer's
saved-writing journal using the same case, whole-address scope, pipeline, and
detector as the active journal. The source and its parent must be private and
owned by the operator. The source must use SQLite delete journal mode, have no
sidecars or other hard links, and the new destination must be outside its
directory. The command accepts the current journal schema and the older
saved-writing schema; it refuses unknown schemas.

```sh
.venv/bin/python tools/stage_privacy_archive.py --archive /private/writing/archive.sqlite3 --case /private/case/case.json --scope /private/case/scope.json --pipeline native --detector wtf_adsb-collection --destination /private/archive-staging
```

The tool copies a read-only snapshot, removes rows for the scoped addresses and
their linked events, clears derived baselines, vacuums the result, and scans it
for the supplied case terms and identifiers. It checks that the source has not
changed and leaves it in place. The private receipt binds the case scope and a
SQLite backup snapshot of the source; its source digest is not necessarily the
digest of the original database file. The replacement and receipt remain held.
SQLite temporary files and filesystem blocks can retain sensitive data.

This stage does not install the archive, remove the original, clean other
copies, or prove erasure. The local cutover can exchange the staged archive
under a hold, but the coordinated release procedure is incomplete. Do not use
these intermediate phases for a live privacy case.

## Stage aircraft exclusions for a privacy case

`tools/stage_privacy_exclusions.py` prepares a private policy and engine
configuration for the same case and whole-address scope. Stop the engine and
remove SQLite sidecars before running it. The supported configuration has one
built-in receiver-service pipeline, with its policy under `/config` if one is
already configured. Its source files, the case, the scope, and their parent
directories must be private and owned by the operator. Use a new private
destination outside the input directories:

```sh
.venv/bin/python tools/stage_privacy_exclusions.py --producer /private/engine-state/engine.sqlite3 --config /private/engine-config/receiver.toml --case /private/case/case.json --scope /private/case/scope.json --destination /private/exclusion-staging
```

The tool verifies that every case event exists and that the configured input
and existing policy match the producer's saved binding. It stages the union of
the existing exclusions and scoped addresses, with a candidate configuration
and a receipt containing the old and new binding digests. The staged policy is
named `aircraft-exclusions.json`; the receipt records its intended path inside
the engine container. Existing exclusions are never removed. The generated
TOML preserves configuration values but not comments. The digests detect
changes but do not authenticate their source. The files and receipt are
sensitive; the policy retains the excluded addresses, and the configuration
can contain private connection details.

Before using the candidate in another held stage, verify it against the same
stopped producer and private inputs:

```sh
.venv/bin/python tools/stage_privacy_exclusions.py --producer /private/engine-state/engine.sqlite3 --config /private/engine-config/receiver.toml --case /private/case/case.json --scope /private/case/scope.json --verify-bundle /private/exclusion-staging
```

Verification regenerates the candidate and compares every file, source digest,
and saved input binding. It does not install anything. An interruption can
leave a private `.privacy-exclusion-check-*` directory beside the bundle.

This only prepares a candidate. It does not change the live policy,
configuration, checkpoint, or binding. Do not install the files independently
or start the engine using them; doing so would reject the saved input binding.
The held transition below coordinates those files, but hold release is not yet
available. A crash can leave a private `.privacy-exclusions-*` directory beside
the destination.

After the local privacy cutover has reached its held state, a separate producer
candidate can be prepared using that transaction and the verified exclusion
bundle:

```sh
.venv/bin/python tools/stage_privacy_exclusion_transition.py --jobs-config /private/config/jobs.json --transaction /private/transactions/privacy-cutover-TRANSACTION_ID --bundle /private/exclusion-staging --destination /private/transition-staging
```

The command rechecks the local holds, the original quarantined producer, the
installed held producer, the mounted engine configuration, and the case-bound
policy. It copies the held producer, updates only its input binding, and keeps
the `privacy_staging` marker in the new copy. The output and its receipt are
private. The installed state and policy remain unchanged. An interruption can
leave a private `.privacy-transition-*` directory beside the destination.
The candidate cannot be activated until the remaining copies, policy, and hold
release are coordinated.

Before using a staged transition in a later cutover step, verify it against the
same held local transaction and exclusion bundle:

```sh
.venv/bin/python tools/stage_privacy_exclusion_transition.py --jobs-config /private/config/jobs.json --transaction /private/transactions/privacy-cutover-TRANSACTION_ID --bundle /private/exclusion-staging --verify-candidate /private/transition-staging
```

Verification regenerates the candidate and compares its producer and receipt
byte for byte while rechecking the held transaction and source inputs. It does
not install the policy or producer. An interruption can leave a private
`.privacy-transition-check-*` directory beside the candidate.

## Install a held aircraft-exclusion transition

With a version-three local cutover held, the engine and viewer stopped, and the
publisher fenced, the verified exclusion bundle and producer candidate can be
installed without releasing the case:

```sh
.venv/bin/python tools/install_privacy_exclusion_transition.py --jobs-config /private/config/jobs.json install --transaction /private/transactions/privacy-cutover-TRANSACTION_ID --bundle /private/exclusion-staging --candidate /private/transition-staging
```

The command rechecks the holds, runtime, candidate, existing state, and mounts.
It writes a private `exclusion-transition.json` journal in the transaction,
then installs the policy, configuration, and held producer in order. It keeps
the original local transaction unchanged, so held Ghost and site operations
remain bound to the same transaction. The previous configuration, an existing
policy if it changed, and the previous held producer remain in private
`.privacy-binding-*` files. The original privacy quarantines also remain.
Retain the exclusion bundle and producer candidate for recovery. A crash can
also leave a private `.privacy-binding-plan-*` temporary file in the
transaction directory.

If interrupted, keep all holds and services stopped, then resume the transition:

```sh
.venv/bin/python tools/install_privacy_exclusion_transition.py --jobs-config /private/config/jobs.json resume --transaction /private/transactions/privacy-cutover-TRANSACTION_ID
```

The regular local cutover resume refuses an unfinished exclusion transition.
After this transition reaches its held state, that command verifies the new
binding alongside the original transaction. A missing hold, changed input,
unexpected mount, or ambiguous exchange stops recovery. This stage does not
activate the engine, retire quarantines or backups, or prove erasure. The full
release procedure remains incomplete; do not use it for a live privacy case.

## Stage a publisher ledger for privacy removal

`tools/stage_privacy_ledger.py` prepares a separately held ledger for the same
event IDs used in producer staging. It verifies the held producer against the
stopped original and traces selected findings through current and historical
ledger bindings. Legacy sources are matched only when their receiver identity
is unambiguous. The tool refuses a finding shared with an unselected producer
event, a selected event with an unselected replacement, a cross-stream binding,
a record with revisions outside the case, or a retained record that still
refers to a selected story or case identifier.
Selecting one observation can remove several whole ledger records and their
revision histories, so the case scope must cover those records.

Fence and drain all publisher jobs, stop the engine, and stage the producer
first. Use the same private case file as the producer stage, a new private
destination outside the source directories, and private operator-owned inputs:

```sh
.venv/bin/python tools/stage_privacy_ledger.py --producer /private/engine-state/engine.sqlite3 --staged-producer /private/producer-staging/engine.sqlite3 --ledger /private/publisher-state/ledger.json --case /private/case/case.json --destination /private/ledger-staging
```

The tool checks the producer and ledger locks, validates the source ledger,
checks for concurrent changes, and writes `ledger.json`, `receipt.json`, and
`ghost-ownership.json`. The ledger is limited to 256 MiB; the destination
filesystem needs three times its size plus 256 MiB of free space. The receipt
binds the staged files to the held producer and original ledger using
checksums, which detect accidental changes but do not authenticate their
source. Linux `renameat2` is required for no-replace publication.

The staged ledger has a `privacy_ledger_staging` marker. Current publisher
readers, ledger validation, staging, and publication refuse a marked ledger;
older versions do not. Do not remove the marker or install the ledger as live
state. The separately held Ghost ownership file is **sensitive**: it retains
record IDs, historical paths, post IDs, and ownership tags from the removed
records. Its claims are hints from the ledger, not a current Ghost inventory or
permission to alter posts. It must itself be included in later cleanup. No
Ghost or website requests are made by this staging tool.

The output scan covers selected byte representations, not every encoding or
derived reference. Publisher status and writer state, Ghost, static releases,
other consumers, backups, and external copies still need coordinated handling.
The original ledger remains unchanged, although its lock file may be created.
Opening the original producer may update its SQLite shared-memory index. An
interruption can leave a private
`.privacy-ledger-*` directory, and temporary files, swap, and filesystem blocks
may retain case data. This is not complete privacy erasure.

## Stage a coordinated publisher recovery bundle

`tools/stage_privacy_publisher.py` combines the held producer, held inbox, and
held ledger for the same case with a private copy of publisher state. Fence and
drain every publisher job, stop the engine, and retain the publisher's
`activation.hold` throughout the operation. Stage the producer, inbox, and
ledger first, using the same case file for each step. The inputs and output
must be private and owned by the operator. Use an empty private output parent
outside the input state directories:

```sh
.venv/bin/python tools/stage_privacy_publisher.py --producer /private/engine-state/engine.sqlite3 --staged-producer /private/producer-staging/engine.sqlite3 --staged-inbox /private/inbox-staging/inbox.sqlite3 --held-ledger /private/ledger-staging --source-state /private/publisher-state --publisher-hold /private/control/activation.hold --case /private/case/case.json --destination /private/bundles/case-001
```

The tool checks the source locks and hold, verifies the earlier stages, and
refuses mismatched state. It reconstructs a held feed and inbox, stages the
current and recognized historical ledgers, removes matching known writer and
weekly records and receipts from the copy, and discards the old snapshot. It
preserves unrelated state and spending reservations, including committed
SQLite WAL entries. The copied budget is paused and marked as held. Current
budget readers refuse that marker; older versions may not. The original state
is unchanged apart from lock and SQLite shared-memory activity.

The result contains `feed/`, `state/`, `receipt.json`, and a separate sensitive
`ghost-ownership.json`. The ownership file retains case identifiers and is
only a set of ledger-derived hints, not a current Ghost inventory. Include it
in eventual cleanup. The receipt records input and output checksums and counts;
checksums detect accidental changes but do not authenticate their source. The
receipt also binds the complete staged feed and state trees and a consistent
source producer snapshot. The held bundle must not be activated or unpaused.
A later coordinated recovery
must rebuild the snapshot and reconcile every publication target first.

The state tree is limited to 100,000 entries and 32 GiB. The identifier scan
is limited to 1,000 identifiers, and the destination filesystem needs three
times the source state size plus the staged producer size and 1 GiB. Scans
include supported compressed content and fail closed on unresolved content,
unknown schema, or remaining case references. They cannot establish that all
encodings or derived references have been found. Existing Ghost posts, website
releases, other consumers, backups, provider caches, and external copies remain
outside this bundle. This operation alone does not complete privacy erasure.

## Install held local privacy replacements

`tools/install_privacy_local.py` can install the held local producer, journal,
identity, feed, publisher state, and any configured viewer archive as one
recoverable cutover. This does not activate them. Use current engine and
publisher images with privacy cutover holds, and restage any journal or publisher bundle made with older receipt
versions. Fence and drain publisher jobs, stop the engine and private viewer,
and inventory every other consumer of the feed and state. Stop any other writer
or reader that cannot tolerate the held generation. The tool detects running
containers with overlapping bind mounts; it cannot discover every host process,
remote consumer, filesystem snapshot, or external copy.

Use the same case, whole-address scope, pipeline, and detector for every stage.
The original producer, journal, identity, inbox, and budget databases must be
stopped with no SQLite WAL, shared-memory, or rollback-journal sidecars. The
configured publisher must use the default `inbox.sqlite3` and `budget.sqlite3`
state paths. The engine must have one supported receiver pipeline and one file
output; supply their configured names. The example below
uses private paths and an existing private transaction parent:

```sh
.venv/bin/python tools/install_privacy_local.py --jobs-config /private/config/jobs.json install --producer /private/engine-state/engine.sqlite3 --staged-producer /private/producer-staging/engine.sqlite3 --journal /private/engine-state/plugins/native/receiver/journal.sqlite3 --identity /private/engine-state/plugins/native/wtf_adsb-collection/identities.sqlite3 --journal-stage /private/journal-staging --bundle /private/bundles/case-001 --feed /private/feed --case /private/case/case.json --scope /private/case/scope.json --pipeline native --detector wtf_adsb-collection --output-name publisher --transaction-parent /private/transactions --compose-directory /opt/docker-compose/adsb
```

If the viewer has an archive, append `--archive /private/writing/archive.sqlite3
--archive-stage /private/archive-staging`, using its actual host path and held
stage. Both are required together. The command locks the archive against other
SQLite writers and verifies that the host file is
the one mounted read-only at the viewer's archive argument, and refuses to
start a new cutover if the archive is missing or mismatched. It regenerates
the stage from the source and compares it before exchanging anything; the
transaction filesystem needs space for that verification. Stop non-SQLite
writers separately. Transactions created
by earlier versions retain their original recovery checks.

The tool drains the configured publisher jobs and locks the engine and job
state. It verifies the case and source snapshot bindings, complete staged
publisher trees, original feed and inbox head, remaining engine files,
configured mounts, stopped
services, the viewer command and mounts, and both image hold guards in
network-disabled containers. It creates
durable cutover holds for the engine and publisher, then atomically exchanges
each target with a verified replacement. The private transaction records the
paths and checksums needed for forward recovery. Each original remains in a
private `.privacy-local-*` quarantine beside its former location and still
contains the selected data. The command prints the transaction path before its
first exchange. If it is killed before that message, inspect the private
transaction parent for an incomplete transaction; no exchange occurs before
the transaction record is durable.

After interruption, keep the holds in place, stop the engine and viewer, and
resume with the transaction path printed by the original command:

```sh
.venv/bin/python tools/install_privacy_local.py --jobs-config /private/config/jobs.json resume --transaction /private/transactions/privacy-cutover-TRANSACTION_ID
```

The resume operation checks the holds, runtime, target identities, and
quarantines, and proceeds forward. A missing hold after any exchange, changed
target, changed replacement, changed runtime, or ambiguous quarantine stops
recovery. Do not remove the cutover holds, start the engine or viewer, or resume
publishing. Ghost, static releases, exclusion policy, all consumers,
quarantined originals, backups, and external copies still need coordinated
handling. This step neither deletes those copies nor proves erasure.

## Assess a Ghost inventory for a privacy case

`tools/assess_privacy_ghost.py` compares the case with a private Ghost
inventory and the ownership hints in the coordinated publisher bundle. Keep
the engine stopped, all publisher jobs drained, the publisher activation hold
in place, and the source state unchanged from bundle creation. Export Ghost
with `tools/export_ghost_inventory.py --include-revisions` as described below.
The optional revision export is sensitive and can be substantially larger.
Use the same case
and producer files used to stage the bundle, and use a new private destination:

```sh
.venv/bin/python tools/assess_privacy_ghost.py --producer /private/engine-state/engine.sqlite3 --staged-producer /private/producer-staging/engine.sqlite3 --source-state /private/publisher-state --publisher-hold /private/control/activation.hold --bundle /private/bundles/case-001 --case /private/case/case.json --inventory /private/inventory/ghost-inventory.json --destination /private/assessments/case-001
```

The tool rechecks producer history, current and recognized historical ledger
records, bundle checksums, and the source state. It reports posts and pages
with case terms or identifiers, ownership candidates, and claims with no
candidate. Matches in current content and API-visible saved revisions are
reported separately. An exact post match requires the recorded Ghost ID, slug, and owner
tag; conflicting claims prevent an exact match. An unmatched claim is not
proof that a post was erased. The resulting `assessment.json` is **sensitive**
and must remain private. It is not permission to change or delete a post.

The Ghost inventory compares both posts and pages across repeated reads, but
it is not an atomic database snapshot and can become stale. Revalidate any
action against current Ghost state. The assessment scans selected
representations of case terms and identifiers in exported post and page data,
including raw and decoded Ghost editor documents;
it does not cover every encoding, legacy or orphaned Ghost revisions, media, static releases,
backups, provider caches, or external copies. A passing assessment does not
prove erasure. Inventories are limited to 256 MiB and 50,000 items. The
assessment permits at most 100,000 included revisions, 1,000 scanned case
identifiers, 5 million claim comparisons, and 100,000 candidates. This tool expects the default
`inbox.sqlite3` and `budget.sqlite3` state paths.
It verifies a private snapshot of the original producer against the bundle.
After a forced interruption, an assessment parent can contain a sensitive
`.privacy-ghost-source-*` directory; remove it only after the process stops.

## Assess a restored Ghost database for a privacy case

The Ghost Admin API does not expose every retained database record. In the
pinned Ghost version, deleting a post also removes its attached revision rows,
but activity records can retain its ID and title. Assess a trusted private
Ghost backup and the case-bound Ghost assessment before planning any removal:

```sh
.venv/bin/python tools/assess_privacy_ghost_database.py assess --backup /private/backup/ghost.tar --case /private/case/case.json --assessment /private/assessments/case-001/assessment.json --ownership /private/bundles/case-001/ghost-ownership.json --destination /private/database-assessments/case-001
```

The tool restores the backup into a temporary internal-only Docker network,
stops the restored Ghost process, disables the cloned database event scheduler,
and scans its base-table text and binary columns for selected case terms,
event IDs, and ownership identifiers, including IDs of posts already deleted
from Ghost. The report identifies matching tables and
columns without including matching values. Its SHA-256 fingerprints identify
the exact matching cell bytes and can help locate rows in a separately restored
database; a fingerprint is not a unique row ID. It and the backup are **sensitive**.
The source backup and the live site are unchanged. A backup can be stale, and
the scan does not cover every encoding, non-text database representation,
media, static releases, other backups, provider caches, or external copies.
No match is not proof of erasure. The scan refuses unsupported schemas, values
over 8 MiB, excessive output or comparisons, and changed inputs.

The temporary database and content copy are removed after the assessment. If
the process is forcibly killed, first verify it is no longer running and then
clean up its labeled resources and private workspace using the same destination
parent:

```sh
.venv/bin/python tools/assess_privacy_ghost_database.py cleanup --parent /private/database-assessments
```

## Stage an offline Ghost database for privacy removal

`tools/stage_privacy_ghost_database.py` can prepare a held SQL export from the
same backup assessed above. It requires a revision-inclusive Ghost assessment,
unambiguous ownership IDs, and the matching database assessment:

```sh
.venv/bin/python tools/stage_privacy_ghost_database.py --backup /private/backup/ghost.tar --case /private/case/case.json --assessment /private/assessments/case-001/assessment.json --ownership /private/bundles/case-001/ghost-ownership.json --database-assessment /private/database-assessments/case-001/assessment.json --destination /private/ghost-staging/case-001
```

Without an inventory, selected posts must already be absent from the backup.
To stage removal of a post that is still present, add `--inventory` with the
same private revision-inclusive inventory used for the assessment. The isolated
database post, ownership tag, authors, metadata, and saved revisions must match
the assessed inventory. Ambiguous claims, shared ownership tags, unsupported
post associations, triggers, or foreign keys cause a refusal. The tool removes
verified posts and their supported links, matching post and tag activity
records, post revisions, and unused case-owned tags. It scans for selected identifiers and
terms, exports a private SQL dump, and restores that dump again in isolation.
The output contains only a guarded `ghost.sql.gz` and a **sensitive** held
receipt. The SQL begins with a refusal statement to prevent ordinary direct
imports; the isolated rehearsal uses a temporary copy without that guard. The
source backup and the live site are unchanged. A failed scan or restore leaves
no published staged directory. Use the cleanup command above with the staging
destination's parent after an interrupted run.

This is a held database component, not an activation procedure or complete
erasure. It does not delete live posts, update media or static releases, remove
prior backups, reconcile other consumers, or prove that external copies are
gone. It also cannot detect every encoding or reference in a database value.
Keep it private and do not install it independently of a coordinated recovery.

## Stage Ghost content for privacy removal

`tools/stage_privacy_ghost_content.py` prepares a held content archive for the
same case, backup, and held SQL database. It removes only the files named in a
private selection and refuses to infer that an image or other media file belongs
to the case. Review the content inventory, the selected posts, their media, and
any transformed copies before making the selection. The selection can include
only regular files under `images/`, `files/`, or `media/`; paths are relative to
the Ghost content directory. An empty selection is permitted when there are no
identified files to remove.

Write a mode-0600 JSON file in a private directory, using the matching values
from the held SQL `receipt.json`. This example uses placeholder checksums:

```json
{"version":1,"case_sha256":"CASE_CHECKSUM","ghost_backup_sha256":"BACKUP_CHECKSUM","staged_sql_sha256":"SQL_CHECKSUM","files":["images/example/selected.jpg"]}
```

Keep the publisher fenced and the source backup unchanged. Run the tool with a
new destination outside the input directories:

```sh
.venv/bin/python tools/stage_privacy_ghost_content.py --backup /private/backup/ghost.tar --case /private/case/case.json --assessment /private/assessments/case-001/assessment.json --ownership /private/bundles/case-001/ghost-ownership.json --held-database /private/ghost-database/case-001 --selection /private/case/content-selection.json --destination /private/ghost-content/case-001
```

The tool checks the input bindings, extracts the trusted content backup into a
private temporary workspace, removes the selected files, and scans the remaining
names and supported file contents for case terms and identifiers, and rejects
unselected files that are byte-identical to a selected file. It restores
the held SQL and new content together in isolated Ghost and MySQL containers,
then checks database text and binary values for the case and selected content
paths and filenames. Filename matching also catches common resized image URLs;
an unrelated shared filename can therefore stop the operation for review. The
tool refuses unsafe archive entries, ambiguous paths, unreadable content,
unsupported links, unresolved scans, changed inputs, and remaining references.
The result is `content.tar.gz` and a sensitive, case-bound `receipt.json`. The
selection and all staging artifacts are sensitive and require later cleanup.
After a forced interruption, use the Ghost assessment cleanup command above
with the content staging destination's parent.

The archive remains held and must not be installed independently. Literal
scans cannot recognize every encoding, resized image, visual subject, or
derived reference, and they cannot establish erasure. Configuration, the live
database and content, static releases, backups, and external copies remain
unchanged. A coordinated recovery still needs to handle all of those copies.

## Prepare a held Ghost cutover package

After installing the matching local replacements and leaving their cutover
holds in place, `tools/prepare_privacy_ghost_cutover.py` can assemble a private
package for the same case. It checks the completed local transaction, the
staging receipts, the original Ghost backup, and the held database and content.
It rereads the package and verifies each payload before publishing the file.
The original backup's configuration archive is excluded, but the package still
contains sensitive original Ghost data. Use a private destination directory
outside the input and transaction directories.

```sh
.venv/bin/python tools/prepare_privacy_ghost_cutover.py --jobs-config /private/config/jobs.json --transaction /private/transactions/privacy-cutover-TRANSACTION_ID --case /private/case/case.json --assessment /private/assessments/case-001/assessment.json --ownership /private/bundles/case-001/ghost-ownership.json --backup /private/backup/ghost.tar --held-database /private/ghost-database/case-001 --held-content /private/ghost-content/case-001 --selection /private/case/content-selection.json --destination /private/ghost-package/case-001.tar
```

The package is held preparation only: it does not replace live Ghost data,
sanitize the public site, remove retained copies, or release the local holds.
An interrupted process can leave a private `.privacy-ghost-package-*` file;
remove it only after confirming that the process has stopped.

For development verification, `make test-ghost-swap-root` uses passwordless
`sudo` and Docker to rehearse a held volume exchange and interrupted recovery
with disposable, uniquely named containers and volumes. It does not use the
production Ghost volumes. The normal `make check` also tests the exchange
journal and its refusal conditions without requiring root.

`tools/privacy_ghost_baseline.py` can compare the package's original Ghost
data with a fresh private SQL dump and the stopped Ghost content volume. Supply
the package's independently recorded SHA-256 digest, and use the same MySQL
dump options as `deploy/ghost/backup.sh`. This read-only check ignores the dump
completion timestamp and rejects other database differences, content changes,
unsupported links, and changes to its input files. Fence all writers before
the comparison and keep them fenced afterwards: the check does not stop Ghost
or reserve the volume for a later replacement.

```sh
.venv/bin/python tools/privacy_ghost_baseline.py --package /private/ghost-package/case-001.tar --expected-package-sha256 PACKAGE_SHA256 --live-sql /private/live-check/ghost.sql.gz --live-content /private/live-ghost-content
```

## Coordinate a held Ghost exchange

`tools/privacy_ghost_coordinator.py` can transfer the case-bound package and
run the held Ghost preparation phases over pinned SSH. The website must have
the matching publisher source installed at
`/usr/local/lib/wtf-adsb/privacy-source`, owned by root and unwritable by the
SSH account. Its `vendor` directory must contain the publisher's locked
runtime dependencies for the website's Python version and architecture.
Install the startup and backup guards described in [hosting](hosting.md)
before using this operation. The SSH key, known-hosts file, and their parent
directories must be private. The target account must be permitted to run the
root-owned receiver with noninteractive `sudo`.

This is an intermediate recovery operation. It stops Ghost and MySQL and keeps
their startup hold in place. It does not publish the sanitized site, clear
quarantined originals or backups, update the exclusion policy, or release the
local and website holds. Do not use these phases as a complete erasure
procedure. The package and transaction directories contain sensitive data.

With the matching local transaction held and its package digest recorded,
the following example runs the phases in order:

```sh
ghost_args=(--jobs-config /private/config/jobs.json --transaction /private/transactions/privacy-cutover-TRANSACTION_ID --package /private/ghost-package/case-001.tar --package-sha256 PACKAGE_SHA256 --ssh-target operator@website.example --ssh-key /private/ssh/key --ssh-known-hosts /private/ssh/known_hosts --ssh-host-key-alias website.example)
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" receive
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" begin
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" quiesce
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" prepare
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" exchange
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" verify-exchange
```

The coordinator verifies the local hold and package before and after each
remote phase. The website records its hold before stopping services, compares
the stopped source with the package, and journals candidate volume identities
before the exchange. The original volumes remain in protected quarantine.
After an interruption, preserve both holds and retry the interrupted phase.
If an exchange journal exists, resume with `exchange`, not `prepare`. A
stopped Ghost requires resuming `quiesce`, not repeating `begin`. An
interrupted transfer may leave a private `.ghost-package-*` file; remove it
only after confirming that the receiver has stopped.

## Retire a static rollback for a privacy case

The static receiver normally keeps the previous site as a rollback copy. After
a replacement production site has been published and verified, the receiver's
explicit privacy operation can retire that old copy. Install the current
`receive-autopilot.py`, `privacy_site_retire.py`, and `tools/privacy_inventory.py`
as root-owned files in `/opt/wtf-adsb/theme-preview` on the static host. Keep
that directory and all three files unwritable by the SSH deployment account.

Fence and drain publishing before starting, and retain the activation hold.
Use the case-bound Ghost ownership and assessment files to create a private
request in a new private directory outside the input directories:

```sh
.venv/bin/python tools/prepare_privacy_static.py --case /private/case/case.json --ownership /private/bundles/case-001/ghost-ownership.json --assessment /private/assessments/case-001/assessment.json --hold /private/control/activation.hold --destination /private/static-case/static-request.json
```

The request contains the case terms, publisher record UUIDs, and the assessed
identifiers, including former paths and Ghost IDs. It rejects ambiguous Ghost
matches and missing post IDs. Add any other relevant literal terms to the case
before preparing its stages. The scanner checks supported literal and encoded
forms, and fails if it encounters content it cannot inspect. Keep the request
and assessment private.

Before deploying a prepared production release, its exact archive can be
checked against this request while the publisher hold is in place:

```sh
.venv/bin/python tools/verify_privacy_static_release.py --request /private/static-case/static-request.json --hold /private/control/activation.hold --archive /private/release/release.tar.gz --release-sha256 RELEASE_SHA256
```

The command checks that the named hold file exists; the operator must verify
that it is the configured publisher hold and that jobs are drained. It verifies
the archive digest and receiver manifest, checks the
production snapshot, and scans the extracted site for the request's terms,
record IDs, and identifiers. It returns the request, archive, and site digests
without installing anything. An interrupted run can leave a private
`.privacy-release-*` directory beside the archive. The check only establishes
that this archive passed the supported scans; the receiver may retain files
from an older release, so assess the actual installed site as described below.
It does not validate the Ghost exchange, remove retained copies, or release a
hold.

The static receiver also has a held installation phase for a checked privacy
release. It does not copy immutable files from the previous site, because those
files can contain the selected data. It scans the replacement before the site
switch, saves the previous site as the rollback, and records a case-specific
`privacy-release.hold`. Older snapshot URLs can therefore stop working.
Ordinary receiver installations refuse to run while that hold exists. An interrupted installation can be retried with
the same request and archive; a changed source, case, or release is refused.
The request is a single JSON line followed immediately by the release archive
on standard input. The request generated above already ends with a newline:

```sh
cat /private/static-case/static-request.json /private/release/release.tar.gz | ssh "$STATIC_HOST" sudo -n python3 /opt/wtf-adsb/theme-preview/receive-autopilot.py --privacy-install RELEASE_SHA256
```

This phase does not verify that Ghost and the local replacement belong to the
same held transaction, retire the rollback, clean backups, or release the static
hold. A guarded coordinator can bind the request to the held local case and
Ghost package, verify the exchange under its locks, and install the checked
archive through the website's root-owned Ghost receiver:

```sh
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" --assessment /private/assessments/case-001/assessment.json --ghost-inventory /private/inventory/ghost-inventory.json --ghost-backup /private/backup/ghost.tar --archive /private/release/release.tar.gz --release-sha256 RELEASE_SHA256 site-install
```

The static receiver and its two dependencies must match the root-owned Ghost
receiver source. The candidate must keep exactly the previously published
record IDs apart from those selected by the case. The coordinator checks the
local hold before and after transfer. Before transfer, it restores the held
Ghost SQL and content into isolated containers, compares the assessed post and
tag inventory with the restored database, and compares the release snapshot
with an in-memory copy of the held ledger and that inventory. It then renders a
new site from that verified snapshot and the held ledger in the pinned publisher
image, with networking disabled and the state and presentation inputs mounted
read-only. The input archive supplies the snapshot; the generated archive is
the one installed. Rendering uses cached airframe photos and offline vector
maps, so map backgrounds can differ from the regular site. It does not mount
Ghost, AI, or SSH credentials. The private `rendered-site` directory retains
the generated archive and its receipt for an identical retry. After a successful
installation the coordinator writes a private `site-install.json` receipt inside
the local transaction, binding the case, backup, inventory, input and generated
releases, snapshot, and site.
The receipt is idempotent and cannot be overwritten with different evidence.
An interrupted
check can leave a private `.privacy-provenance-*` directory containing a
restore marker and sensitive data. After confirming the process has stopped,
clean its isolated Docker resources before removing that directory:

```sh
.venv/bin/python -c 'import sys; from pathlib import Path; from tools import restore_ghost_backup as r; p = Path(sys.argv[1]); r.cleanup(p / "restore.json", p)' /private/release/.privacy-provenance-EXAMPLE
```

An interrupted render can leave a private `.privacy-render-*` directory inside
the transaction. Its `container.json` identifies the isolated container. After
confirming that the coordinating process has stopped, remove that exact Docker
container, verify that Docker no longer lists it, and then remove the private
workspace before retrying.

The coordinator can then assess and retire the matching rollback while the
same local, Ghost, and static-site holds remain in place:

```sh
.venv/bin/python tools/privacy_ghost_coordinator.py "${ghost_args[@]}" --assessment /private/assessments/case-001/assessment.json site-retire
```

This requires the `site-install.json` and `rendered-site` receipts from the
installation. It verifies the installed release and its case, assesses the
current site and rollback under the website locks, and records a private
`site-retirement-plan.json` before requesting deletion. The rollback must
still match the original site captured by the installation and the assessed
inventory. This coordinated command removes that old site even if the scan
finds no case reference, because the scan cannot recognize every representation.
The receiver journals its deletion and the local coordinator records a private
`site-retirement.json` on success. If interrupted or the response is lost, keep
all holds and retry the same command; it uses the original plan and does not
reassess a partially deleted rollback. The operation stops if the site, case,
receipt, or held evidence changes. A missing rollback needs separate assessment.

This removes only the matched static rollback. It does not clean other backups,
quarantined originals, or external copies, update the exclusion policy, or
release the holds. A complete release procedure is not yet available. Do not
use these intermediate phases for a live case until those steps are in place;
retain all holds if an installation is interrupted.

With the SSH alias for the static host in `STATIC_HOST`, first assess the
current production site and its rollback copy:

```sh
umask 077
ssh "$STATIC_HOST" sudo -n python3 /opt/wtf-adsb/theme-preview/receive-autopilot.py --privacy-assess < /private/static-case/static-request.json > /private/static-case/static-assessment.json
```

The assessment returns a case digest, `site_sha256` and `backup_sha256`
inventory digests, plus `backup_present` and `backup_matches` flags. It refuses
a site that still contains a selected record or scanned case reference. If the
matching rollback is present, bind the response to the same case and hold,
writing a new request in another private directory:

```sh
.venv/bin/python tools/prepare_privacy_static.py --case /private/case/case.json --ownership /private/bundles/case-001/ghost-ownership.json --assessment /private/assessments/case-001/assessment.json --hold /private/control/activation.hold --site-assessment /private/static-case/static-assessment.json --destination /private/static-ready/static-retirement.json
```

Then run:

```sh
ssh "$STATIC_HOST" sudo -n python3 /opt/wtf-adsb/theme-preview/receive-autopilot.py --privacy-retire < /private/static-ready/static-retirement.json
```

The receiver checks both inventories again under its writer lock, journals the
operation, moves the rollback out of the recovery path, and deletes it. It
keeps a private completion receipt, so the same request can be retried safely.
If interrupted, normal release recovery refuses to run until the same request
finishes the retirement. Preserve the request until completion. A missing
rollback is reported separately; a rollback with no detected case reference
is not deleted.

This removes one retained static copy. It does not clean Ghost, the current
site, other releases or backups, caches, external copies, or filesystem
snapshots, and the scan cannot prove absence of every transformed reference.
Coordinate those locations before calling a privacy case complete.

## Offline local feed retention

`tools/compact_local_feed.py` is an operator-run coordinator for an engine and
publisher on the same Linux host. It requires both projects' Python packages in
the command environment. Upgrade and verify the engine and every consumer
first: an older consumer can refuse a retained suffix even after it imported it.
Back up the complete deployment and rehearse its restore separately. Inventory
every consumer; the coordinator can protect only the inboxes it is given.

Fence and drain all publisher jobs, stop the engine, and create an inbox
checkpoint for every consumer. Supply each inbox and its corresponding trusted
checkpoint as a separate `--consumer` pair. Use the configured engine output
name and a new receipt path in a private directory:

```sh
python tools/compact_local_feed.py --state-directory /private/engine-state --feed /private/feed --output-name files --consumer /private/publisher-state/inbox.sqlite3 /private/checkpoints/inbox-001 --keep 5000 --receipt /private/retention/operation-001.json
```

The coordinator locks the stopped engine state and each listed inbox, verifies
identities, delivery cursors, checkpoints, batch hashes, and the oldest consumer
boundary, then durably records the plan before replacing the manifest and
removing the covered batch files. It retains at least `--keep` batches. It does
not prune the engine journal, outbox, publisher state, or independent backups.
The engine can retain undelivered later changes in its outbox; its output cursor
must match the current feed head, so those changes can be delivered after restart.
If interrupted after the manifest changes, leave the receipt and checkpoints in
place and rerun the command with the same arguments plus `--resume`. If it
stopped before the manifest changed, `--resume` refuses to delete anything;
use a new receipt for a fresh attempt. Restore service only after inspecting the
result, then verify consumer catch-up. The tool does not schedule itself or
fence, stop, or restart services.

## Historical type-frequency decisions

Some frozen stories predate saved type-frequency decisions. When a frozen
story lacks that decision, a same-type identity story within 30 days is held
by both selection and publication. The hold means the earlier
frequency is unknown; it does not assert that the type was routine. A saved
true or false decision remains authoritative. Review the original coverage
evidence before recording a missing decision, and preserve the ledger and its
publication history when doing so.

## Inventory and dry runs

Export the current Ghost posts and pages through its private Admin API. This
reads Ghost without modifying posts:

```sh
.venv/bin/python tools/export_ghost_inventory.py --config .private/autopilot/config.json --output .private/ghost-inventory.json
```

For a privacy assessment, add `--include-revisions` to include the saved post
and page revisions returned by the Admin API. The export checks the relation
and repeated reads, with bounded response and collection sizes. This does not
include older revision tables or revisions without a current post or page.

Choose a new output path if an inventory already exists. Use the saved inventory
for an offline publication comparison:

```sh
.venv/bin/python tools/run_autopilot.py --config .private/autopilot/config.json --dry-run --inventory .private/ghost-inventory.json --output artifacts/ghost-theme/comparison
.venv/bin/python tools/run_public_writer.py --config .private/autopilot/config.json --dry-run
.venv/bin/python tools/run_weekly.py --config .private/autopilot/config.json --plan
```

Dry runs make no paid requests or publication writes. A rendering comparison
needs the verified media cache that a real release would use. Missing required
cached assets stop the build. Generated comparison files stay under `artifacts/`.
`--no-deploy` on a real autopilot pass still writes to Ghost.

## Unattended publication and writing

After migration validation, one active timer set may run:

```sh
.venv/bin/python tools/run_public_writer.py --config .private/autopilot/config.json
.venv/bin/python tools/run_weekly.py --config .private/autopilot/config.json
.venv/bin/python tools/run_autopilot.py --config .private/autopilot/config.json
```

The first two commands can buy AI requests within the shared configured budget.
The final command writes to Ghost and deploys the checked static site. Paid
writers reserve spending before requests and retain uncertain reservations.
Keep the [AI environment settings](../deploy/ghost-preview/ai.env.example)
consistent across those writers.

Pause or resume paid work for the shared budget store:

```sh
.venv/bin/python tools/run_public_writer.py --config .private/autopilot/config.json --pause-ai
.venv/bin/python tools/run_public_writer.py --config .private/autopilot/config.json --resume-ai
```

A migrated store starts paused, including a destination whose migration failed.
Reconcile outstanding requests and fix the migration before resuming. Pausing AI
does not stop deterministic publication or withdraw existing stories. Eligible
observations need no manual draft approval. The standalone ledger and weekly
editorial helpers are optional maintenance workflows.

## Story inputs and reference upkeep

Each pass loads two inputs from `state_dir` beside the evidence: sourced type
profiles and cached Wikidata answers for watchlist entry links. Before staging, a
real pass looks up a few uncached entry links, the candidates' first and then
those of records already in the ledger; a failed lookup leaves the warning
`entity_lookup_failed` and publication continues. Dry runs and simulations only
read the cache. To have later passes look every cached answer up again while
stories keep the old answer until a fresh one replaces it:

```sh
.venv/bin/python tools/run_autopilot.py --config .private/autopilot/config.json --refresh-entities
```

Type speed norms arrive with the evidence (contract 1.1.0, `context.type_norms`);
a story keeps the first norm it was staged with. The publisher computes none. A
speed story staged from a 1.0.0 observation, which names no norms, is still
staged, without one; the pass leaves the warning `type_norm_unexported` with the
story keys in its status.

`tools/update_watchlist.py` fetches a reviewed, commit-pinned Plane Alert CSV and
its license into a private cache (`.private/watchlists` by default) and writes
the `current.json` pin. The publisher runtime does not read it: watchlist matches
arrive in the engine's evidence. The engine's watchlist enrichment consumes the
pin through its references directory (its Compose file reads
`WATCHLIST_CACHE=/references/watchlist.json` from `ENGINE_REFERENCE_DIR`), so
install the pin there for new matches. Nothing fetches the CSV at runtime.

`tools/type_name_gaps.py` lists aircraft type designators the story engine
cannot name, from a read-only copy of the engine journal or a ledger copy,
into a gap list under `.private/`, and merges reviewed names into
`type_names.json` with its content hash. `tools/audit_exceptions.py` reads a
ledger without changing it and lists where the stored exception decision changes
a reader's answer; an unexpected difference exits with status 1.

`tools/kinds_golden.py` and `tools/publish_golden.py` record the kind tables and
the publication decisions of named scenarios; `tests/test_kinds_golden.py` and
`tests/test_publish_golden.py` compare fresh recordings with
`tests/fixtures/`. Record a fixture again with `--write` only when a change to
those tables or decisions is intended.

`tools/fuzz_wire.py` mutates feed observations at random and compares
`wire.validate_observation` with the same checks over the complete published
schema; any disagreement exits with status 1. It is offline and reads the example
batch, or the batches of a feed directory given with `--feed`.

## Story kinds, holds, and explainers

Six kinds from the engine have stories: `winds_aloft_day`, `foreign_military`,
`first_operator_here`, `aerobatic_practice`, `unregistered_address`, and
`racetrack_orbit`. Two topics are new: Winds aloft (`/topics/winds-aloft/`,
under Performance) and Unlisted addresses (`/topics/unlisted-addresses/`, under
Data quality). Foreign military listings join Notable aircraft, operator first
sightings join First sightings, aerobatic practice joins Flight shapes, and
racetrack orbits join Holding patterns.

A winds aloft day is a subjectless story. It is about the day, and the aircraft
it names are examples. Its public event has an empty `aircraft` block and
`subjectless: true`, and its article path is
`/stories/winds-aloft-<d>-<mon>-<yyyy>/`, with `winds-aloft-2-<d>-<mon>-<yyyy>`
for a second story of that date. The page gets a day summary card in place of a
track map and has no photo, type box, or type research. No address-keyed repeat
rule holds a winds day, and a winds day holds no other story by address; only
its three-day series rule applies.

An unlisted address waits before it can publish. For seven days after its first
sighting the selection report gives `registry_lag`. After that it gives
`type_check_stale` until a registry answer dated at least seven days after the
first sighting arrives. A registry that lists the address blocks the story
(`registry_lists_address`), and this kind's check never goes stale. For every
other kind, a failed or outdated type check stops holding a story 30 days after
the first sighting and then counts as unavailable; a finding that was never
checked keeps holding, since the absence of a check says nothing. Identity stories about a listed type
refuse a direct ADS-B ground speed the type cannot reach, or a pressure altitude
more than 2,000 ft above its ceiling (`reading_implausible`); a published story
that fails this gate is suspended at the next pass. Aerobatic practice tagged
near an airport or on a runway circuit, and holding shorter than 20 minutes, are
context only.

The weekly run writes the Canadian address explainer once, when three published
type mismatch stories about addresses in Canada's allocation exist. It saves
the receipt as `weekly/explainer-canadian-addresses.json` under `state_dir`,
records the page in the ledger under `explainers`, and reports its state under
`explainers` in the run status and in `--plan`. A failed attempt waits a day.
After three refusals the explainer is recorded as `given_up` with its date and
is tried again, once, only after 30 days; `--plan` shows it as given up.
Each export links the covered stories to `/explainers/canadian-addresses/`
through `related` and carries the page in the snapshot's `explainers` key.
Without `reference_dir`, no address resolves to an allocation, so no explainer
is written.

### Upgrading to these kinds

- Copy the new `deploy/ghost-preview/receive-autopilot.py` to the static release
  host before the first release. It never counts a change to an event's
  `related` list as a correction, and it accepts `headline_measurements` and
  `registration_photo` on an event that lacked them. Any other change is still a
  correction to the receiver: revised template text, a story rewritten for its
  new context line, and a story suspended by the plausibility gate all count.
- The first refresh after the deploy revises stories whose facts changed: every
  kind gained a context line, and a story with an earlier story of its
  registration within 60 days gained a repeat fact and related links. A story
  still held back is skipped by `refresh_prose`, so it gains no related links,
  context line, or `type.profile` until it is released.
- Stories published earlier keep their older frames. The new prose checks
  apply to new text only.
- Records rendered by this release carry `type.profile` in their routing, which
  earlier releases refuse. A rollback needs a routing migration that removes it.
- `curation.VERSION` is 12. Stored decisions keep their exceptional standing, so
  the change does not re-evaluate published stories.

## Readership statistics

The public proxy writes a JSON access log of the public host only
([Caddyfile](../deploy/ghost/Caddyfile)): time, client address, method, path
without its query, status, user agent, referrer host, and the country code a
proxy in front supplies (Cloudflare's, in the template). Request headers,
cookies, and response headers are dropped; files roll at 1 MiB and are deleted
after 14 days. The
[stats service](../deploy/ghost/wtf-adsb-stats.service) and its
[timer](../deploy/ghost/wtf-adsb-stats.timer) run `tools/site_stats.py`, copied
to `/opt/wtf-adsb/site_stats.py`, at 00:10 UTC to summarize the previous UTC day
into private, cookieless aggregates under `/opt/wtf-adsb/stats`, without network
access. When you install the unit, change its `SITE_ORIGIN` line from
`https://example.com` to your `site_origin`, or your own pages count as
referrers. Output holds no client address, hash of one, query string, or full user
agent. The job fails, rather than skips, when the log is missing.

## Deployment templates and recovery

The [Ghost Compose file](../deploy/ghost/compose.yaml) contains the CMS, database,
public proxy, and private network client. The [static-site Compose file](../deploy/ghost-preview/compose.yaml)
serves checked releases on loopback behind the proxy. [Systemd templates](../deploy/ghost-preview/wtf-adsb-autopilot.service)
use `~/src/wtf-adsb-publisher` and `/srv/wtf-adsb-publisher/config/jobs.json`;
writer and weekly service/timer pairs sit beside the autopilot pair. Adapt paths
and secrets to the deployment before installation. Installing a template must
not enable a second writer set. Leave the networks and secrets of any other
Compose project on the host with the project that owns them.

The services use the host's standard-library Python to supervise immutable
application images. Node, Chromium, and application dependencies run inside the
image. Source Make checks still select the theme's pinned Node binary through
`PATH`. The system-wide Node installation need not change. See
[container jobs](container-jobs.md) for launch holds, overdue alerts, startup
reconciliation, and the weekly follow-up.

The installed Ghost settings must match the privacy safeguards in
[ghost.production.example.json](../deploy/ghost/ghost.production.example.json):
no private-admin redirect and no Portal, stock search, or comments scripts. The theme
supplies its own search. `make test-ghost` checks these settings against the
pinned image; it does not establish the running site's configuration.

Back up the whole stopped publisher state, configuration, AI environment, and
checked static release. Preserve the inbox, ledger, spending store, receipts,
research, and media caches together. Copying an open SQLite file can miss its WAL;
use SQLite's backup API or stop its writers first. [Ghost backup templates](../deploy/ghost/backup.sh)
cover CMS state separately. Keep recovery copies private. After a migration,
retain the previous project until [cutover and rollback checks](migration.md) pass.

Monitor imported cursor/health with the status command, service exit status, and
private per-run reports. A fresh import alone does not prove Ghost or static
publication succeeded. On an uncertain Ghost write, preserve receipts and let
ownership/revision reconciliation run; do not delete state to force a retry.

## Aircraft photos and third-party image requests

With `airframe_photos: true`, the publisher maintains a private Planespotters
response cache for at most 24 hours. It checks the returned thumbnail and photo
page hosts, registration, and credit, then adds the photo only to the matching
article page. The browser loads that thumbnail from `t.plnspttrs.net`; the site
never proxies it or adds it to feeds, search, social images, or the evidence feed.
The public proxy permits that host in its image policy. Other page resources
remain on the site's own origin. See the [theme guide](../tools/ghost-theme/README.md)
for media caches and release checks.
