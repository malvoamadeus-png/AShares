# Unified A-share backend deployment

This directory contains the production artifacts for the post-V1 runtime:

- `a-share-controller.service`: the only long-running `systemd` unit
- `a-share.env.example`: production environment template

The formal backend runtime is:

- one controller process
- multiple one-shot worker subprocesses
- direct Supabase writes for the sector/five-element pipeline
- no formal `NewsAnalysis.py` or `v2_daemon.py` service loop

`web` deployment is intentionally out of scope for this phase.

## 1. Prepare the host

Example target:

- CentOS / Alibaba Cloud Linux
- Python 3.11+
- `systemd`

Suggested layout:

- app code: `/opt/a-share/app`
- virtualenv: `/opt/a-share/.venv`
- env file: `/etc/a-share/a-share.env`
- runtime state: `/var/lib/a-share`

## 2. Install code and dependencies

```bash
sudo mkdir -p /opt/a-share /etc/a-share /var/lib/a-share
sudo chown -R $USER:$USER /opt/a-share
cp -R /path/to/repo /opt/a-share/app
python3 -m venv /opt/a-share/.venv
/opt/a-share/.venv/bin/pip install --upgrade pip
/opt/a-share/.venv/bin/pip install -r /opt/a-share/app/requirements.txt
```

## 3. Apply Supabase schema

Apply both SQL files in Supabase SQL Editor or your migration pipeline:

1. `/opt/a-share/app/v2_schema.sql`
2. `/opt/a-share/app/sector_supabase_schema.sql`

The sector tables added in this phase are:

- `sector_daily_ranking`
- `sector_stock_daily`
- `sector_research_daily`
- `sector_research_meta`
- `industry_sector_momentum_daily`

## 4. One-time historical SQLite import

SQLite is no longer a runtime dependency. It is only used once during the initial migration.

Copy the current local `sector_ranking.db` to the server temporarily, then run:

```bash
/opt/a-share/.venv/bin/python /opt/a-share/app/supabase_sync.py --db-path /tmp/sector_ranking.db --dry-run
/opt/a-share/.venv/bin/python /opt/a-share/app/supabase_sync.py --db-path /tmp/sector_ranking.db
```

Recommended validation after import:

- compare row counts table by table
- sample several trade dates
- spot-check `sector_research_daily` content
- rerun the import once to confirm idempotency for upsert-based tables

After validation, remove the temporary SQLite copy. Do not keep SQLite mounted into production.

## 5. Configure environment

```bash
sudo cp /opt/a-share/app/deployment/a-share.env.example /etc/a-share/a-share.env
sudo chmod 600 /etc/a-share/a-share.env
```

Fill in the real secrets before starting the service.

Important production defaults:

- keep `A_SHARE_DISABLE_DOTENV=1`
- do not rely on repo `.env`
- use `SUPABASE_SERVICE_ROLE_KEY` for backend writes

## 6. Install and start systemd service

```bash
sudo cp /opt/a-share/app/deployment/a-share-controller.service /etc/systemd/system/a-share-controller.service
sudo systemctl daemon-reload
sudo systemctl enable --now a-share-controller.service
```

## 7. Operations

Check service logs:

```bash
sudo journalctl -u a-share-controller.service -f
```

Check controller state:

```bash
/opt/a-share/.venv/bin/python /opt/a-share/app/controller.py status
/opt/a-share/.venv/bin/python /opt/a-share/app/controller.py list-jobs
```

Manual backfill / rerun:

```bash
/opt/a-share/.venv/bin/python /opt/a-share/app/controller.py run-job sector_daily
/opt/a-share/.venv/bin/python /opt/a-share/app/controller.py run-job v2_analysis
```

## 8. Expected schedule

- `v2_fetch`: every 1 minute
- `v2_analysis`: every 15 minutes
- `v2_watch`: 08:00 and 22:00 China time
- `sector_daily`: 15:20 China time on trade days
