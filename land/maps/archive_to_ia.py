#!/usr/bin/env python3
"""Streaming Google Drive -> Internet Archive archiver for Bangladesh Mouza Maps.

Reuses the core streaming engine in `scripts/gdrive_to_ia.py`:
- COPY ONLY (read-only Drive access, never modifies or deletes Drive files)
- Excludes OS junk and 0-byte files
- Deduplicates exact SHA-256 matches while preserving original filenames/formats
- Splits by division/district into IA items <= 950 files and <= 45 GiB:
  - `bd-mouza-maps-documentation`
  - `bd-mouza-maps-<division>-<district>[-partXX]`
- Uploads SHA256SUMS.txt and verifies every item (file count, size, MD5, HTTP 200)
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gdrive_to_ia as core  # noqa: E402

MOUZA_ROOT_ID = "1sPrrrWXaAsWByTms7Kwcnq230QkZFW4u"
DIVISIONS = [
    "Barishal",
    "Chattogram",
    "Dhaka",
    "Khulna",
    "Mymensingh",
    "Rajshahi",
    "Rangpur",
    "Sylhet",
]

MOUZAMAP_RE = re.compile(
    r"(?:\s*[-–—_]\s*)?\(\s*(?:https?://)?(?:www\.)?mouza\s*map\.(?:tech|com|org|net|bd|info)[^)]*\)"
    r"|(?:https?://)?(?:www\.)?mouza\s*map\.(?:tech|com|org|net|bd|info)",
    re.IGNORECASE,
)


def clean_mouza_filename(name: str) -> str:
    """Strip third-party mouzamap.* domain tags and _result suffixes from map filenames."""
    p = Path(name)
    stem = MOUZAMAP_RE.sub("", p.stem)
    stem = re.sub(r"(?:_result)+$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"[\s\-–—_]+$", "", stem).strip()
    if not stem:
        stem = p.stem
    return f"{stem}{p.suffix}"


def clean_mouza_rel_path(rel_path: str) -> str:
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if not parts:
        return rel_path
    parts[-1] = clean_mouza_filename(parts[-1])
    return "/".join(parts)


def build_documentation_plan(drive, dedup_sha: set[str], max_files: int, max_bytes: int) -> list[dict]:
    """Build IA item plan for root-level documentation/catalog files in Mouza Drive root."""
    children = drive.list_children_detailed(MOUZA_ROOT_ID)
    doc_files = []
    for item in sorted(children, key=lambda x: ((x.get("name") or "").lower(), x.get("id") or "")):
        if item.get("mimeType") == "application/vnd.google-apps.folder":
            continue
        name = item.get("name") or ""
        size = int(item.get("size") or 0) if item.get("size") is not None else None
        if core.is_junk_file(name, size):
            continue
        sha256 = (item.get("sha256Checksum") or "").strip().lower()
        if sha256:
            if sha256 in dedup_sha:
                continue
            dedup_sha.add(sha256)
        doc_files.append(
            {
                "id": item["id"],
                "name": name,
                "rel_path": name,
                "mime_type": item.get("mimeType") or "",
                "size": size or 0,
                "sha256": sha256,
                "md5": (item.get("md5Checksum") or "").strip().lower(),
            }
        )

    items = core.partition_files(
        doc_files,
        ia_prefix="bd-mouza-maps-documentation",
        title_prefix="Bangladesh Mouza Maps — Documentation & Catalog",
        max_files=max_files,
        max_bytes=max_bytes,
    )
    for it in items:
        it["division"] = "Documentation"
        it["district"] = "Documentation"
    return items


def build_division_plan(
    drive,
    division_name: str,
    division_folder_id: str,
    dedup_sha: set[str],
    max_files: int,
    max_bytes: int,
) -> tuple[list[dict], dict]:
    """Crawl one division folder and partition each district into IA items <= 950 files and <= 45 GiB."""
    children = drive.list_children_detailed(division_folder_id)
    districts = [
        c
        for c in children
        if c.get("mimeType") == "application/vnd.google-apps.folder"
        and not core.is_junk_folder(c.get("name") or "")
    ]
    districts.sort(key=lambda x: (x.get("name") or "").lower())

    all_items = []
    div_stats = {
        "division": division_name,
        "districts": len(districts),
        "unique_files": 0,
        "unique_bytes": 0,
        "skipped_duplicate_sha256": 0,
        "skipped_junk": 0,
        "skipped_zero_byte": 0,
    }

    div_slug = core.slugify(division_name, max_len=24)
    for dist in districts:
        dist_name = dist["name"]
        dist_id = dist["id"]
        dist_slug = core.slugify(dist_name, max_len=28)
        print(f"  Crawling {division_name}/{dist_name} ({dist_id})...", flush=True)
        files, st = core.crawl_drive_folder(drive, dist_id, dedup_sha256=dedup_sha)
        for f in files:
            f["name"] = clean_mouza_filename(f["name"])
            f["rel_path"] = clean_mouza_rel_path(f["rel_path"])

        div_stats["unique_files"] += st["unique_files"]
        div_stats["unique_bytes"] += st["unique_bytes"]
        div_stats["skipped_duplicate_sha256"] += st["skipped_duplicate_sha256"]
        div_stats["skipped_junk"] += st["skipped_junk"]
        div_stats["skipped_zero_byte"] += st["skipped_zero_byte"]

        ia_prefix = f"bd-mouza-maps-{div_slug}-{dist_slug}"
        title_prefix = f"Bangladesh Mouza Maps — {division_name} Division — {dist_name} District"
        part_items = core.partition_files(
            files,
            ia_prefix=ia_prefix,
            title_prefix=title_prefix,
            max_files=max_files,
            max_bytes=max_bytes,
        )
        for it in part_items:
            it["division"] = division_name
            it["district"] = dist_name
        all_items.extend(part_items)

    return all_items, div_stats


def main():
    parser = argparse.ArgumentParser(description="Archive Bangladesh Mouza Maps from Google Drive to Internet Archive.")
    parser.add_argument(
        "--division",
        default="all",
        help="Target division ('Documentation', one of the 8 divisions, or 'all')",
    )
    parser.add_argument("--max-files", type=int, default=core.DEFAULT_MAX_FILES)
    parser.add_argument("--max-gb", type=float, default=45.0)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--limit-minutes", type=int, default=315)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--plan-out", default="")
    parser.add_argument("--report-out", default="")
    args = parser.parse_args()

    if args.limit_minutes > 0:
        core.DEADLINE_TS = time.time() + (args.limit_minutes * 60)

    drive = core.create_gdrive_backend()
    max_bytes = int(args.max_gb * 1024 * 1024 * 1024)
    dedup_sha: set[str] = set()

    target = args.division.strip()
    targets = ["Documentation"] + DIVISIONS if target.lower() == "all" else [target]

    # Discover division folder IDs from Drive root
    root_children = drive.list_children_detailed(MOUZA_ROOT_ID)
    div_folder_map = {
        c["name"].lower(): (c["name"], c["id"])
        for c in root_children
        if c.get("mimeType") == "application/vnd.google-apps.folder"
    }

    full_plan = []
    all_stats = []
    for t in targets:
        if t.lower() == "documentation":
            print("Planning Documentation item from Mouza root...", flush=True)
            full_plan.extend(build_documentation_plan(drive, dedup_sha, args.max_files, max_bytes))
            continue
        key = t.lower()
        if key not in div_folder_map:
            raise RuntimeError(f"Division '{t}' not found under Google Drive folder {MOUZA_ROOT_ID}")
        div_name, div_id = div_folder_map[key]
        print(f"Planning division: {div_name} ({div_id})...", flush=True)
        items, st = build_division_plan(drive, div_name, div_id, dedup_sha, args.max_files, max_bytes)
        full_plan.extend(items)
        all_stats.append(st)

    total_files = sum(it["file_count"] for it in full_plan)
    total_gb = sum(it["total_bytes"] for it in full_plan) / (1024**3)
    print(
        f"Plan ready: {len(full_plan)} IA items, {total_files:,} unique files, {total_gb:.2f} GiB.",
        flush=True,
    )

    if args.plan_out:
        Path(args.plan_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.plan_out).write_text(
            json.dumps({"stats": all_stats, "items": full_plan}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    if args.plan_only:
        for it in full_plan:
            print(
                f"  - {it['identifier']}: {it['file_count']} files, {it['total_bytes'] / (1024**3):.2f} GiB",
                flush=True,
            )
        return

    session = core.get_ia_session()
    reports = []
    any_failed = False
    hit_time_limit = False

    for item_plan in full_plan:
        if core.STOP_EVENT.is_set() or core.deadline_reached():
            hit_time_limit = True
            break
        div_name = item_plan.get("division", "Bangladesh")
        dist_name = item_plan.get("district", "")
        upazilas = sorted(
            {
                core.clean_subject_tag(f["rel_path"].split("/")[0])
                for f in item_plan["files"]
                if "/" in f["rel_path"] and core.clean_subject_tag(f["rel_path"].split("/")[0])
            }
        )
        subjects = [
            "Bangladesh",
            "Mouza Maps",
            "Cadastral Maps",
            "Land Records",
            "Bangladesh Biggest Public Database",
            "CS SA RS BS Mouza Map",
            "বাংলাদেশ মৌজা ম্যাপ",
            div_name,
        ]
        if dist_name and dist_name != div_name:
            subjects.append(dist_name)
        subjects.extend(upazilas[:25])

        part_suffix = (
            f" (Part {item_plan['part']:02d}/{item_plan['total_parts']:02d})"
            if item_plan.get("total_parts", 1) > 1
            else ""
        )
        seo_title = (
            item_plan["title"]
            if div_name == "Documentation"
            else f"Bangladesh Mouza Maps: {dist_name} District, {div_name} Division — CS, SA, RS, BS Cadastral Maps{part_suffix} | Bangladesh Biggest Public Database"
        )
        upazila_text = f" Upazilas included: {', '.join(upazilas)}." if upazilas else ""
        idx_in_plan = plan.index(item_plan)
        nav_text = core.build_part_nav_text(plan, idx_in_plan)
        metadata = {
            "mediatype": "texts",
            "language": ["ben", "eng"],
            "title": seo_title,
            "creator": "Bangladesh Biggest Public Database",
            "subject": subjects,
            "description": (
                f"Official Bangladesh Mouza Maps (মৌজা ম্যাপ) for {dist_name} District, {div_name} Division "
                f"({item_plan['file_count']} files, {item_plan['total_bytes'] / (1024**3):.2f} GiB).{upazila_text}{nav_text} "
                f"Includes CS, SA, RS, BS, and Diara cadastral survey maps in original PDF/image formats. "
                f"Free public archive by Bangladesh Biggest Public Database: "
                f"https://github.com/salman-anik/bangladesh-biggest-public-database/blob/main/ARCHIVE_INDEX.md"
            ),
        }
        ok, rep = core.process_ia_item(
            drive,
            session,
            item_plan,
            metadata=metadata,
            workers=args.workers,
            runtime_dedup_sha256=dedup_sha,
            cleanup_stale_ia_pattern=MOUZAMAP_RE,
        )
        reports.append(rep)
        if rep.get("partial"):
            hit_time_limit = True
            break
        if not ok:
            any_failed = True

    if args.report_out:
        Path(args.report_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report_out).write_text(json.dumps(reports, indent=2, ensure_ascii=False), encoding="utf-8")

    core.write_step_summary(f"Mouza Maps Archive — {target}", reports, hit_time_limit)

    if any_failed and not hit_time_limit:
        sys.exit(1)


if __name__ == "__main__":
    main()
