# Update the server with the new UP data

This guide is for the **DevOps team**. It updates the live dashboard with the new
code and the new Uttar Pradesh (UP) data.

**Nothing is downloaded from election websites, and nothing is re-processed.** The
data is already prepared in a file inside the repository. The server only imports it.

## In short

```bash
sudo bash /var/www/Boot-Intelligence/scripts/deploy/update_server.sh
```

Run it **after** pull request #7 is merged into `main`. It takes a few minutes.

## What this update contains

| | Before | After |
|---|---|---|
| UP seats with polling stations | 105 of 403 | **401 of 403** |
| UP polling stations | — | **170,149** |
| UP booth result sheets (2012, 2017, 2022) | 1,097 of 1,209 | **1,202 of 1,209** |
| UP official seat results | none | **all 403 seats, 3 years** |

- **Code:** new readers, and small dashboard changes (labels for scanned and older lists).
- **Data:** `deploy/up_data.sqlite3.gz` (47 MB, about 653,000 rows).
- **Database:** 4 new optional columns. They are added automatically; nothing is removed.
- **New Python package:** `msoffcrypto-tool`. The script installs it.
- **Not needed on the server:** Tesseract, OpenCV or any OCR tool.

## What does not change

- **Uttarakhand data:** not touched. **Don't** import a new Uttarakhand file this time.
- **Telangana data:** its file hasn't changed, so the script skips it.
- **nginx, firewall and `.env`:** not touched.

## Before you start

| Check | Command |
|---|---|
| PR #7 is merged into `main` | look on GitHub |
| You can use root | `sudo -v` |
| The app is at the usual place | `ls /var/www/Boot-Intelligence` |
| The conda env exists | `ls /root/miniconda3/envs/booth/bin/python` |
| About 1 GB of free disk space | `df -h /var/www /var/backups` |
| `pg_dump` is available (for the backup) | `command -v pg_dump` |

If `pg_dump` is missing, the script asks before going on without a backup. Answer
**N** and make a backup by hand first.

## Step by step

### 1. Run the update

```bash
sudo bash /var/www/Boot-Intelligence/scripts/deploy/update_server.sh
```

### 2. What the script does

| Step | What happens |
|---|---|
| 1/7 | Backs up the database to `/var/backups/booth-intel/before-update-<date>.dump` |
| 2/7 | Gets the latest code from `main` (local changes on the server are stashed) |
| 3/7 | Installs Python packages into the conda env |
| 4/7 | Adds the new database columns |
| 5-6/7 | Imports every changed file in `deploy/` (here: `up_data.sqlite3.gz`) |
| 7/7 | Restarts the `booth-intel` service |

- The import replaces **only the UP rows**.
- It runs as **one transaction**: it either fully works or changes nothing.
- A file that was already imported, unchanged, is skipped.
- The import log is saved in `/var/www/Boot-Intelligence/data/processed/update-<date>.log`.

### 3. A good result looks like this

Near the end of the output:

```text
  up_data.sqlite3.gz: importing (only the states in the file are added or replaced)
...
imported Uttar Pradesh: 653,438 rows
...
==> 7/7 restart booth-intel
● booth-intel.service ...
     Active: active (running)
```

### 4. Check the live dashboard

Open the dashboard and switch the **State** dropdown to **Uttar Pradesh**.

| Check | What you should see |
|---|---|
| UP overview | 403 constituencies; 401 of them have polling stations |
| Any seat's results page | Booth results for 2012, 2017 and 2022 |
| A station from a scanned list | A **"Review required"** note |
| Seat 1 Behat | An **"Older list"** label |
| Uttarakhand and Telangana | Same as before |

Seats 213 and 242 have no polling stations. That is expected.

## Options

| Option | Use it to |
|---|---|
| `BRANCH=feature/up-full-booth-data` | update **before** the merge (not recommended for production) |
| `FORCE_IMPORT=1` | import the data file again even if it was imported already |
| `SKIP_DATA=1` | update only the code, load no data |
| `SERVICE=<name>` | use a different systemd service name |
| `APP_DIR=<path>` | use a different app folder |
| `ENV_DIR=<path>` | use a different conda env |

Example:

```bash
sudo FORCE_IMPORT=1 bash /var/www/Boot-Intelligence/scripts/deploy/update_server.sh
```

## If something goes wrong

| Problem | What to do |
|---|---|
| `import of up_data.sqlite3.gz failed` | Nothing was changed (one transaction). Send the log file to the data owner. |
| `... is not gzip` | The data file is damaged. Run `git -C /var/www/Boot-Intelligence pull` and try again. |
| `no conda env at ...` | Add `ENV_DIR=/path/to/envs/booth` |
| `could not back up automatically` | Answer **N**, back up by hand, then run the script again |
| The service doesn't start | `sudo journalctl -u booth-intel -n 50` |
| Warning: `the app is on SQLite, not PostgreSQL` | Check `DATABASE_URL` in `/var/www/Boot-Intelligence/.env` |

Running the script again is safe. It skips what is already done.

## Rolling back

Only needed if the new version must be undone.

1. **Stop the service:**
   ```bash
   sudo systemctl stop booth-intel
   ```
2. **Restore the database** from the backup made in step 1/7:
   ```bash
   DB_URL="$(grep -E '^DATABASE_URL=' /var/www/Boot-Intelligence/.env | cut -d= -f2- | sed 's#+psycopg##')"
   sudo pg_restore --clean --if-exists --no-owner --dbname="$DB_URL" \
       /var/backups/booth-intel/before-update-<date>.dump
   ```
3. **Go back to the old code.** Find the commit from before the update, then check it out:
   ```bash
   cd /var/www/Boot-Intelligence
   git log --oneline -5
   sudo -u "$(stat -c %U .)" git checkout <old-commit>
   ```
4. **Start the service:**
   ```bash
   sudo systemctl start booth-intel
   ```

## Known gaps in the data (not server problems)

- **No polling stations** for seats 213 and 242. Their scanned lists were unclear.
- **7 booth result sheets are missing:** 2012 seats 111, 306, 348; 2017 seats 19,
  165, 317; 2022 seat 334.
- **Station names read from scans can have spelling mistakes.** They always show
  "Review required".
- **Most stations have no voter count.** The new lists don't print it.

## Related guides

- Developer's local check: [LOCAL_CHECK_UBUNTU.md](LOCAL_CHECK_UBUNTU.md)
- Full setup and first install: [DEPLOYMENT.md](DEPLOYMENT.md)
