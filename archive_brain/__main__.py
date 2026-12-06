"""Command line entry point: python -m archive_brain <report|clean|restore|brain|auto> ..."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

from archive_brain import brain, feedback
from archive_brain.archives import ArchiveResult, inspect_archive
from archive_brain.cleanup import MANIFEST_NAME, apply_cleanup, plan_cleanup, restore
from archive_brain.scan import QUARANTINE_DIRNAME, ScanResult, find_archives, scan


def _human(n: float) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB"):
        if size < 1024:
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _folder(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_dir():
        raise SystemExit(f"not a folder: {value}")
    return path.resolve()


def format_report(result: ScanResult, archives: list[ArchiveResult]) -> str:
    root = result.root
    ok = sum(a.status == "ok" for a in archives)
    corrupt = sum(a.status == "corrupt" for a in archives)
    unchecked = sum(a.status == "unsupported" for a in archives)
    out = [
        f"Folder: {root}",
        "",
        f"Files:            {result.regular_files} ({_human(result.total_bytes)})",
        f"Archives:         {len(archives)} (ok {ok}, corrupt {corrupt}, not checked {unchecked})",
        f"Duplicate groups: {len(result.duplicate_groups)} (~{_human(result.duplicate_bytes)} reclaimable)",
        f"Empty files:      {len(result.empty)}",
        f"Broken symlinks:  {len(result.broken_links)}",
        f"Junk files:       {len(result.junk)}",
    ]
    if result.errors:
        out.append(f"Read errors:      {len(result.errors)}")

    needs_attention = [a for a in archives if a.status != "ok"]
    if needs_attention:
        out += ["", "Archives needing attention (clean never touches archives):"]
        for a in needs_attention:
            out.append(f"  [{a.status.upper()}] {_rel(a.path, root)}")
            for problem in a.problems[:5]:
                out.append(f"      problem: {problem}")
            for note in a.notes[:3]:
                out.append(f"      note: {note}")

    if result.duplicate_groups:
        out += ["", "Duplicates (first path in each group is kept by clean):"]
        for group in result.duplicate_groups:
            out.append(f"  keep  {_rel(group[0], root)}")
            for path in group[1:]:
                out.append(f"  dup   {_rel(path, root)}")

    for title, items in (
        ("Empty files", result.empty),
        ("Broken symlinks", result.broken_links),
        ("Junk files", result.junk),
    ):
        if items:
            out += ["", f"{title}:"] + [f"  {_rel(p, root)}" for p in items]
    return "\n".join(out)


def _upload(plan: brain.BrainPlan, store_name: str, prune: bool) -> int:
    try:
        from anthropic import Anthropic, APIError  # imported here so report and clean need no SDK or key
    except ImportError:
        print("The anthropic package is missing. Install it with: pip install -r archive_brain/requirements.txt")
        return 1
    try:
        sync = brain.MemorySync(Anthropic(), store_name)
        store_id = sync.ensure_store()
        report = sync.sync(store_id, plan.docs, prune=prune)
    except APIError as exc:
        print(f"API error: {exc}")
        return 1
    except TypeError as exc:
        # The SDK raises TypeError (not APIError) when no credentials are configured at all.
        if "authentication method" not in str(exc):
            raise
        print("No Anthropic credentials found. Set ANTHROPIC_API_KEY, or run `ant auth login`, then try again.")
        return 1
    print(
        f"Memory store {store_id}: created {report.created}, updated {report.updated}, "
        f"unchanged {report.unchanged}, deleted {report.deleted}."
    )
    print("To let an agent use it, attach it when creating a session: "
          f"resources=[{{'type': 'memory_store', 'memory_store_id': '{store_id}'}}].")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    root = _folder(args.folder)
    result = scan(root)
    archives = [inspect_archive(p) for p in result.archives]
    print(format_report(result, archives))
    return 0


def cmd_clean(args: argparse.Namespace) -> int:
    root = _folder(args.folder)
    actions, skipped = feedback.filter_actions(root, plan_cleanup(scan(root)))
    if skipped:
        print(f"Skipped {skipped} file(s) you restored earlier (see {QUARANTINE_DIRNAME}/learned.json).")
    if not actions:
        print("Nothing to clean.")
        return 0
    total = sum(a.size for a in actions)
    print(f"Planned: {len(actions)} file(s), {_human(total)}")
    for action in actions:
        print(f"  {action.reason:<40} {_rel(action.path, root)}")
    if not args.apply:
        print("\nDry run: nothing was moved. Run again with --apply to move these to the quarantine folder.")
        return 0
    if not args.yes:
        try:
            answer = input(f"\nMove {len(actions)} file(s) to {root / QUARANTINE_DIRNAME}? [y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() != "y":
            print("Cancelled.")
            return 1
    qdir = apply_cleanup(root, actions)
    print(f"Moved {len(actions)} file(s). Manifest: {qdir / 'manifest.json'}")
    print(f"Undo with: python -m archive_brain restore {qdir}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    qdir = Path(args.quarantine_dir)
    entries = json.loads((qdir / MANIFEST_NAME).read_text(encoding="utf-8"))
    restored, errors = restore(qdir)

    # Each file restored by hand is a suggestion the user rejected. Remember it.
    root = qdir.parent.parent
    learned = []
    for entry in entries:
        original, quarantined = Path(entry["original"]), Path(entry["quarantined"])
        if os.path.lexists(original) and not os.path.lexists(quarantined):
            try:
                learned.append(original.relative_to(root).as_posix())
            except ValueError:
                pass
    if learned:
        feedback.record_rejected(root, learned)

    print(f"Restored {restored} file(s).")
    if learned:
        print(f"Learned: {len(learned)} path(s) will not be suggested for cleanup again.")
    for error in errors:
        print(f"  {error}")
    return 0 if not errors else 1


def cmd_brain(args: argparse.Namespace) -> int:
    root = _folder(args.folder)
    results = [inspect_archive(p) for p in find_archives(root)]
    plan = brain.build_plan(root, results)
    size = sum(len(d.content.encode("utf-8")) for d in plan.docs)
    print(f"Archives read: {len(results)}")
    print(f"Memories to write: {len(plan.docs)} ({_human(size)})")
    if plan.skipped:
        print(f"Left out: {len(plan.skipped)}")
        for source, reason in plan.skipped[:50]:
            print(f"  {source}: {reason}")
    if not args.yes:
        print(
            f"\nDry run: nothing was sent. Run again with --yes to write to the memory store "
            f"named {args.store_name!r}."
        )
        print("Uploading sends the archive text to Anthropic's API.")
        return 0
    return _upload(plan, args.store_name, args.prune)


def cmd_auto(args: argparse.Namespace) -> int:
    """Re-scan on a schedule. Writes a report per run. Cleanup and upload happen only if you ask for them."""
    root = _folder(args.folder)
    runs = root / QUARANTINE_DIRNAME / "runs"
    last_state = None
    print(f"Watching {root} every {args.interval} min" + (" (once)" if args.once else "") + ". Ctrl-C to stop.")
    try:
        while True:
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            result = scan(root)
            archives = [inspect_archive(p) for p in result.archives]

            runs.mkdir(parents=True, exist_ok=True)
            report_path = runs / f"{stamp}.txt"
            report_path.write_text(format_report(result, archives), encoding="utf-8")

            state = {
                "duplicate_groups": len(result.duplicate_groups),
                "empty": len(result.empty),
                "broken_links": len(result.broken_links),
                "junk": len(result.junk),
                "corrupt_archives": sorted(a.path.name for a in archives if a.status == "corrupt"),
            }
            if state != last_state:
                print(f"[{stamp}] changed: {state}  report: {report_path}")
            last_state = state

            if args.clean:
                actions, _ = feedback.filter_actions(root, plan_cleanup(result))
                if actions:
                    qdir = apply_cleanup(root, actions)
                    print(f"[{stamp}] auto-cleaned {len(actions)} file(s) -> {qdir}")
            if args.brain:
                _upload(brain.build_plan(root, archives), args.store_name, prune=False)

            if args.once:
                return 0
            time.sleep(args.interval * 60)
    except KeyboardInterrupt:
        print("Stopped.")
        return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="archive_brain", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("report", help="Check archives and list duplicate, empty, broken and junk files (read-only).")
    p.add_argument("folder")

    p = sub.add_parser("clean", help="Move duplicates, empty files, broken links and junk to quarantine. Dry run unless --apply.")
    p.add_argument("folder")
    p.add_argument("--apply", action="store_true", help="actually move the files")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")

    p = sub.add_parser("restore", help="Move files back from a quarantine run. Restored paths are not suggested again.")
    p.add_argument("quarantine_dir")

    p = sub.add_parser("brain", help="Load archive text into a Claude memory store. Dry run unless --yes.")
    p.add_argument("folder")
    p.add_argument("--store-name", default=brain.STORE_NAME)
    p.add_argument("--yes", action="store_true", help="upload to the memory store")
    p.add_argument("--prune", action="store_true", help="delete store memories under /archives/ that are no longer in the folder")

    p = sub.add_parser("auto", help="Re-scan on a schedule and log each run. Optional: auto-clean and upload.")
    p.add_argument("folder")
    p.add_argument("--interval", type=float, default=60, help="minutes between runs (default 60)")
    p.add_argument("--once", action="store_true", help="run once and exit (for cron)")
    p.add_argument("--clean", action="store_true", help="also move planned duplicates/junk/empty/broken to quarantine each run")
    p.add_argument("--brain", action="store_true", help="also sync archive text to the memory store each run (needs an API key)")
    p.add_argument("--store-name", default=brain.STORE_NAME)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    handlers = {
        "report": cmd_report,
        "clean": cmd_clean,
        "restore": cmd_restore,
        "brain": cmd_brain,
        "auto": cmd_auto,
    }
    return handlers[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
