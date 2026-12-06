# Archive Brain

A command-line tool that does three things to a folder:

1. **Checks archives** (zip, tar, tar.gz/bz2/xz, gz, bz2, xz) for corruption, CRC errors and unsafe member paths. Archives are read in memory and never extracted to disk.
2. **Cleans up** duplicate files, empty files, broken symlinks and junk files (`.DS_Store`, `Thumbs.db`, `*.tmp`, `*.part`, `._*`, …). It is a dry run unless you pass `--apply`, and it **moves** files into a quarantine folder instead of erasing them. Every move can be undone.
3. **Loads archive text into a "brain"**: a Claude Managed Agents memory store named `archive-brain`. Agents you attach it to can read it in later sessions.

Archives themselves are never removed by `clean`. A corrupt archive is reported so you can decide what to do with it.

## Setup

```bash
pip install -r archive_brain/requirements.txt
export ANTHROPIC_API_KEY=...   # or run: ant auth login
```

Only the `brain` command needs an API key. `report` and `clean` work offline.

## Usage

Run from the repository root:

```bash
# 1. Read-only report: archive health, duplicates, empty files, broken links, junk
python -m archive_brain report ~/Downloads/archives

# 2. Dry run of cleanup (default). Shows what would move.
python -m archive_brain clean ~/Downloads/archives

# 3. Actually move them to .archive-brain-quarantine/<timestamp>/ (asks for confirmation)
python -m archive_brain clean ~/Downloads/archives --apply

# Undo a cleanup run
python -m archive_brain restore ~/Downloads/archives/.archive-brain-quarantine/<timestamp>

# 4. Dry run of the brain upload (default). Shows what would be written, nothing is sent.
python -m archive_brain brain ~/Downloads/archives

# 5. Upload archive text to the memory store
python -m archive_brain brain ~/Downloads/archives --yes

# Also delete store memories under /archives/ whose source files are gone
python -m archive_brain brain ~/Downloads/archives --yes --prune
```

When you run `brain --yes`, the archive text is sent to Anthropic's API.

## Automation

`auto` re-scans the folder and writes a report to `.archive-brain-quarantine/runs/` each time. It logs only when something changed. Cleanup and upload stay off unless you ask for them:

```bash
# Watch every hour (Ctrl-C to stop)
python -m archive_brain auto ~/Downloads/archives

# Also move planned cleanups to quarantine on each run (reversible)
python -m archive_brain auto ~/Downloads/archives --clean

# Also sync archive text to the memory store on each run (needs an API key)
python -m archive_brain auto ~/Downloads/archives --brain
```

For a cron job, use `--once` and point cron at the command. Run this from the repository root:

```bash
0 * * * * cd /path/to/learn-claude-code && python -m archive_brain auto ~/Downloads/archives --once --brain
```

## Self-improvement

When you `restore` a file that `clean` moved, the app records that path in `.archive-brain-quarantine/learned.json`. Later `clean` plans leave those paths alone, so a suggestion you reversed is not repeated. Nothing else is inferred, and files change only through an explicit command.

## Rules and safety

- **Duplicates:** files are compared by size, then SHA-256. The copy with the shortest path is kept, and the rest are quarantined. Hard links are not treated as duplicates.
- **Empty files:** zero-byte files are quarantined. Empty `__init__.py` files count too, so check the report before you `--apply`.
- **Archives** are never quarantined. Only the report says whether they are corrupt.
- **Brain uploads skip secrets:** any archive text that looks like a credential (private keys, AWS/Anthropic/GitHub/Slack tokens, `password=`-style assignments) is left out, and the reason is listed in `/index.md` as a label only. Stored memories are returned to later sessions verbatim, so a leaked key would be replayed every time.
- **Size limits:** text members over 2 MB are skipped, and at most 50 MB of text is loaded per archive. Each memory document stays under the 100 KB API limit and is split into parts when needed.
- **Unsupported formats:** `.7z` and `.rar` are listed as "not checked". The app does not read them.

## Layout

| File | Purpose |
| --- | --- |
| `scan.py` | Walk the folder; find duplicates, empty files, broken links, junk |
| `archives.py` | Check archives and read text members in memory |
| `cleanup.py` | Plan moves, apply them to quarantine, restore them |
| `brain.py` | Build memory documents, skip secrets, upsert into the memory store |
| `__main__.py` | Command-line interface |
| `tests/test_app.py` | Unit tests (fake memory-store client, no network) |

## Tests

```bash
python -m unittest archive_brain.tests.test_app
```
