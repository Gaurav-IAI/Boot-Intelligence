# Check the update on your own computer (Ubuntu)

This guide is for the **developer**. Use it to check the Uttar Pradesh (UP) update on
your own Ubuntu computer **before** it goes to the server.

You will not download anything from election websites, and you don't need any OCR
tools. All the data is already in one file in the repository.

## What this update adds

| | Before | After |
|---|---|---|
| UP seats with polling stations | 105 of 403 | **401 of 403** |
| UP polling stations | — | **170,149** |
| UP booth result sheets (2012, 2017, 2022) | 1,097 of 1,209 | **1,202 of 1,209** |
| UP official seat results | none | **all 403 seats, 3 years** |

The data travels in `deploy/up_data.sqlite3.gz` (47 MB, about 653,000 rows).

## Before you start

You need:

- Ubuntu with **Python 3.11 or newer** (`python3 --version`)
- **git**
- about **1 GB of free disk space**

If Python's `venv` tool is missing, install it with:

```bash
sudo apt install python3-venv
```

## Pick one way to check

| | Way A: your existing setup | Way B: a fresh copy |
|---|---|---|
| Use it when | you already run the dashboard | you want a quick look |
| Database | the one in your `.env` (usually PostgreSQL) | a new SQLite file |
| Needs the Uttarakhand file (`uk_data.sqlite3.gz`) | **yes** | no |
| Tests the same database type as the server | **yes** | no |

**Way A is the better check**, because the server also uses PostgreSQL.

---

## Way A: your existing setup

### 1. Get the new code

Until the pull request is merged, the update is on the branch
`feature/up-full-booth-data`.

```bash
cd /path/to/Boot-Intelligence
git fetch origin
git checkout feature/up-full-booth-data
git pull
```

After the merge, use `main` instead:

```bash
git checkout main
git pull
```

### 2. Run the preview script

Give it the Uttarakhand file you were sent privately:

```bash
bash scripts/deploy/preview_local.sh ~/Downloads/uk_data.sqlite3.gz
```

The script runs these steps in order:

1. installs the Python packages
2. opens your database
3. **backs up your current data** to `data/processed/backups/`
4. imports the UP, Telangana and Uttarakhand files
5. prints what each state now holds
6. starts the dashboard at **http://127.0.0.1:8000**

Each import changes only its own state, and it either fully works or changes nothing.

Useful options:

```bash
PORT=8001 bash scripts/deploy/preview_local.sh ~/Downloads/uk_data.sqlite3.gz   # another port
NO_SERVE=1 bash scripts/deploy/preview_local.sh ~/Downloads/uk_data.sqlite3.gz  # load and check only
```

### 3. Undo, if you need to

At the end, the script prints a command to restore the backup it made. It looks
like this:

```bash
PYTHONPATH=src .venv/bin/python -m app import-state --file data/processed/backups/before-preview-<date>.sqlite3.gz
```

---

## Way B: a fresh copy

This uses a new SQLite file, so it doesn't touch any database you already have.

```bash
git clone https://github.com/Gaurav-IAI/Boot-Intelligence.git booth-check
cd booth-check
git checkout feature/up-full-booth-data        # use "main" after the merge

python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

mkdir -p data
export PYTHONPATH=src
export DATABASE_URL="sqlite:///$PWD/data/check.sqlite3"

.venv/bin/python -m app import-state --file deploy/up_data.sqlite3.gz
.venv/bin/python -m app import-state --file deploy/tg_data.sqlite3.gz
.venv/bin/python -m app serve --skip-pipeline
```

- The UP import should end with: `imported Uttar Pradesh: 653,438 rows`
- Then open **http://127.0.0.1:8000**.
- Press **Ctrl+C** to stop the dashboard.

`--skip-pipeline` opens the dashboard straight away. Without it, the app first
checks the election websites for new data.

Uttarakhand will be empty in Way B. That is expected.

---

## What to check on the dashboard

Switch the **State** dropdown at the top to **Uttar Pradesh**.

| Check | What you should see |
|---|---|
| UP overview | 403 constituencies; 401 of them have polling stations |
| Seat 64 Sikandrabad | Polling stations read from a scanned list |
| Any station from a scanned list | A **"Review required"** note saying it was read by OCR |
| Seat 1 Behat | An **"Older list"** label (list from January 2026) |
| Seats 213 and 242 | No polling stations (expected, see below) |
| Any seat's results page | Booth results for 2012, 2017 and 2022 |
| Uttarakhand and Telangana | Same as before (Way A only for Uttarakhand) |

Open seats from the UP constituency list. Page addresses like `/ac/96` depend on
the database, so they can differ between computers.

## Known gaps (expected, not bugs)

- **No polling stations for seats 213 and 242.** Their scanned lists were too
  unclear to read at least 90% of the station numbers.
- **7 booth result sheets are missing:** 2012 seats 111, 306, 348; 2017 seats 19,
  165, 317; 2022 seat 334.
- **Names from scanned lists can have spelling mistakes.** In about 30 seats they
  can be hard to read. These stations always say "Review required".
- **38 seats use an older list** (November 2025 to January 2026). They show an
  "Older list" label.
- **Most stations have no voter count.** The new lists don't print it.

## If something goes wrong

| Problem | Fix |
|---|---|
| `python3: command not found` or venv error | `sudo apt install python3 python3-venv` |
| `Python ... is older than 3.11` | Install Python 3.11 or newer |
| `Uttarakhand file not found` (Way A) | Pass the file's path, or use Way B |
| `port 8000 is in use` | Stop the old dashboard, or add `PORT=8001` |
| `... is not a complete .gz file` | Download the file again |
| Import failed | Nothing was changed. Send the last lines of the output to the data owner |

## When the check looks right

1. Merge **pull request #7** into `main` on GitHub.
2. Tell the DevOps team to update the server. Their guide is
   [SERVER_UPDATE_DEVOPS.md](SERVER_UPDATE_DEVOPS.md).
