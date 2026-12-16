# bhauto

Run as many isolated BloodHound CE instances as you want, side by side, with one command each.
Every instance gets its own containers, volumes and free ports, and keeps its data across
stop/start/restart until you delete it, and can be backed up to a single file.

Inspired by [bloodhound-automation](https://github.com/Tanguy-Boisset/bloodhound-automation).

## Setup

Needs Docker with the compose plugin (`docker compose version`) and Python 3.11+.
Standard library only: no pip install, no venv. Just run `./bhauto.py`.
If Docker is missing, not running, or your user can't access it, bhauto says so and how to fix it.

`config.toml` (committed, it's only for local instances) holds the default admin password
(`BLSP@ssw0rd!`), the neo4j password, the image tag for new instances, the bind address
(127.0.0.1 by default), the base ports, whether new instances autostart, and Neo4j memory.

## Usage

```bash
./bhauto.py create acme              # new instance on free ports, waits until it's ready
./bhauto.py create globex            # a second one next to it (8081, 7688, 7475...)
./bhauto.py list                     # status, URLs, versions of all instances
./bhauto.py info acme                # URLs + credentials

./bhauto.py upload acme ~/loot/20261214_BloodHound.zip   # zips, JSON files or folders
./bhauto.py clear acme               # wipe graph data, keep the instance (--all: history too)

./bhauto.py stop acme                # data is kept;  stop --all  stops everything
./bhauto.py start acme               # back up with the same data, ports and version
./bhauto.py restart acme
./bhauto.py logs acme bloodhound -f
./bhauto.py open acme                # web UI in your browser

./bhauto.py backup acme              # stops it briefly, writes backups/acme-<date>.tar
./bhauto.py restore backups/acme-20261214-173301.tar --name acme-copy

./bhauto.py set acme --neo4j-heap 4G --neo4j-pagecache 4G   # more memory for big domains
./bhauto.py set acme --autostart on   # start with Docker / after reboots (then: restart acme)

./bhauto.py upgrade acme             # pull latest and move this instance to it
./bhauto.py upgrade acme --tag 8     # or a specific version
./bhauto.py delete acme              # removes containers AND volumes (asks first)
```

Common `create` options: `--tag 9.11.0`, `--password ...`, `--host 0.0.0.0`,
`--web-port/--bolt-port/--neo4j-http-port`, `--autostart on|off`, `--neo4j-heap/--neo4j-pagecache`,
`--no-start`.

## How it works

- Each instance lives in `projects/<name>/` with its own `docker-compose.yml` (copied from
  `templates/`), a generated `.env`, and `project.json` (state: ports, tag, passwords).
  `docker compose` works directly in that folder if you need it.
- The compose project is named `bhauto-<name>`, so containers, volumes and networks never collide.
- Ports start at 8080 / 7687 / 7474 and go up to the first free port. Ports belonging to stopped
  instances stay reserved. If something else has taken one, `start <name> --new-ports` picks new ones.
- The admin password is set through BloodHound's `bhe_default_admin_password`, so there is
  no log scraping or forced password reset.
- **The admin password never expires.** BloodHound expires passwords after 90 days, and an
  expired password blocks the API (so `upload`/`clear` would break). On every start bhauto sets
  the admin's expiry to 9999 and the expiry window to 100 years in the instance's database.
- After an instance first starts on `latest`, it is **pinned** to the exact version it got
  (e.g. `9.11.0`). Instances share docker's image tags, so without pinning, upgrading one
  instance would silently upgrade every other `latest` instance on its next start. Only
  `upgrade` changes an instance's version.
- Autostart is off by default (each instance holds Neo4j + Postgres in memory). With
  `--autostart on` an instance uses `restart: unless-stopped` and comes back after reboots.
- Neo4j memory settings go into a generated `docker-compose.override.yml` in the instance folder.
- Uploads are streamed from disk, so multi-GB collections don't need that much RAM.
- A backup (`backups/<name>-<date>.tar`, readable only by you since it holds the passwords) contains
  the instance's settings, its compose file and both database volumes. `restore` recreates it,
  on its original ports if they're free.

## Upgrading notes

BloodHound migrates its Postgres schema on upgrade. Jumping several major versions at once can
fail (7.1 → 9.x does). In that case go one major at a time (`upgrade x --tag 8`, then
`upgrade x`). A failed migration leaves the data untouched, and `upgrade x --tag <old version>`
rolls back. The error message prints the exact command.
