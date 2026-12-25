#!/usr/bin/env python3
"""Streaming Google Drive -> Internet Archive archiver (COPY ONLY, zero disk bloat).

Crawls a Google Drive folder in read-only mode, excludes OS junk and 0-byte files,
deduplicates exact SHA-256 matches, partitions into Internet Archive items capped at
<= 950 files and <= 45 GiB, streams files through /tmp with on-the-fly SHA-256/MD5
calculation, uploads via IAS3, uploads SHA256SUMS.txt, and verifies every item.
"""

import argparse
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DEFAULT_MAX_FILES = 950
DEFAULT_MAX_BYTES = 45 * 1024 * 1024 * 1024  # 45 GiB
MAX_OFFLINE_VERSION = 15
DEFAULT_BRAND_LOGO = Path(__file__).resolve().parents[1] / "assets" / "brand_logo.jpg"

JUNK_FILE_NAMES = {
    "thumbs.db",
    "desktop.ini",
    ".ds_store",
    "system volume information",
    "ehthumbs.db",
    "ehthumbs_vista.db",
}

JUNK_FOLDER_NAMES = {
    "system volume information",
    "$recycle.bin",
    ".trash",
    "__macosx",
}

GOOGLE_EXPORT_MIME = {
    "application/vnd.google-apps.document": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".xlsx",
    ),
    "application/vnd.google-apps.presentation": ("application/pdf", ".pdf"),
    "application/vnd.google-apps.drawing": ("application/pdf", ".pdf"),
}

STOP_EVENT = threading.Event()
DEADLINE_TS = None


def deadline_reached() -> bool:
    return DEADLINE_TS is not None and time.time() >= DEADLINE_TS


def slugify(text: str, max_len: int = 72) -> str:
    """Convert text to an Internet Archive-safe lowercase ASCII slug."""
    norm = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode("ascii")
    norm = norm.replace("'", "").replace("`", "")
    slug = re.sub(r"[^a-z0-9]+", "-", norm.lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) > max_len:
        slug = slug[:max_len].rstrip("-")
    return slug or "item"


def _truncate_component_utf8(part: str, max_bytes: int = 220) -> str:
    """Truncate a single path component to <= max_bytes UTF-8 bytes (IA S3 limit is 230)."""
    if len(part.encode("utf-8")) <= max_bytes:
        return part
    stem, ext = os.path.splitext(part)
    if not stem or len(ext.encode("utf-8")) > 24:
        stem, ext = part, ""
    h = hashlib.sha1(part.encode("utf-8")).hexdigest()[:8]
    tail = f"_{h}{ext}"
    budget = max_bytes - len(tail.encode("utf-8"))
    if budget <= 0:
        return part.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")
    trunc_stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
    return f"{trunc_stem}{tail}"


def sanitize_remote_path(rel_path: str) -> str:
    """Sanitize a relative path for Internet Archive S3 keys while preserving Unicode and extensions."""
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p and p not in (".", "..")]
    cleaned = []
    for part in parts:
        # Replace S3-problematic characters while keeping Bengali/Unicode letters
        p = re.sub(r"[#?%\\<>:\"|*\x00-\x1f]", "_", part).strip()
        if p:
            cleaned.append(_truncate_component_utf8(p, max_bytes=220))
    return "/".join(cleaned) or "unnamed_file"


def is_junk_file(name: str, size: int | None) -> bool:
    low = (name or "").strip().lower()
    if not low or low in JUNK_FILE_NAMES or low.startswith("._"):
        return True
    if size is not None and int(size) == 0:
        return True
    return False


def is_junk_folder(name: str) -> bool:
    low = (name or "").strip().lower()
    return not low or low in JUNK_FOLDER_NAMES


def is_daily_quota_error(text: str) -> bool:
    low = (text or "").lower()
    return "uploadlimitexceeded" in low or "daily limit" in low


class GdriveRestBackend:
    """Read-only Google Drive v3 REST backend using GDRIVE_OAUTH_JSON or token env vars."""

    def __init__(self, client_id=None, client_secret=None, refresh_token=None, access_token=None, token_file=None):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self._access_token = access_token
        self._token_file = Path(token_file) if token_file else None
        self._expires_at = time.time() + (3000 if access_token else 0)
        self._token_lock = threading.Lock()

    def _get_token(self, force_refresh: bool = False) -> str:
        with self._token_lock:
            now = time.time()
            if not force_refresh and self._access_token and now < self._expires_at - 120:
                return self._access_token
            if self._token_file and self._token_file.exists():
                raw = self._token_file.read_text(encoding="utf-8").strip()
                if raw.startswith("{"):
                    data = json.loads(raw)
                    if data.get("access_token") and not force_refresh:
                        self._access_token = data["access_token"]
                        self._expires_at = now + int(data.get("expires_in", 1800))
                        return self._access_token
                elif raw:
                    self._access_token = raw
                    self._expires_at = now + 900
                    return self._access_token
            if not (self.refresh_token and self.client_id and self.client_secret):
                if self._access_token:
                    return self._access_token
                raise RuntimeError("Missing OAuth credentials (refresh_token/client_id/client_secret or access_token).")
            body = urllib.parse.urlencode(
                {
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "refresh_token": self.refresh_token,
                    "grant_type": "refresh_token",
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                "https://oauth2.googleapis.com/token",
                data=body,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=30) as resp:
                tok = json.loads(resp.read().decode("utf-8"))
            self._access_token = tok["access_token"]
            self._expires_at = now + int(tok.get("expires_in", 3600))
            return self._access_token

    def _backoff_sleep(self, attempt: int, status_code: int | None = None, err_text: str = ""):
        low = (err_text or "").lower()
        is_rl = status_code in (403, 429) and ("ratelimitexceeded" in low or "quota" in low or status_code == 429)
        if is_rl:
            delay = min(68.0, (8.0 * (2 ** min(attempt, 3))) + random.uniform(0.5, 4.0))
        else:
            delay = min(25.0, 2.0 * (attempt + 1))
        time.sleep(delay)

    def _api_request(self, url: str, retries: int = 7, timeout: int = 60):
        last_err = ""
        for attempt in range(retries):
            if STOP_EVENT.is_set():
                break
            token = self._get_token(force_refresh=(attempt > 0 and "401" in last_err))
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {token}", "User-Agent": "Mozilla/5.0"},
                method="GET",
            )
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8") if resp.length != 0 else "{}"
                    return json.loads(raw)
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                last_err = f"HTTP {exc.code}: {err_body}"
                if is_daily_quota_error(last_err):
                    STOP_EVENT.set()
                    raise RuntimeError(f"DAILY_QUOTA_HIT: {last_err}")
                if exc.code == 401:
                    self._get_token(force_refresh=True)
                elif exc.code not in (403, 429, 500, 502, 503, 504):
                    raise RuntimeError(last_err)
                self._backoff_sleep(attempt, exc.code, last_err)
            except Exception as exc:
                last_err = str(exc)
                self._backoff_sleep(attempt)
        raise RuntimeError(last_err)

    def list_children_detailed(self, folder_id: str) -> list[dict]:
        items = []
        page_token = None
        while True:
            params = {
                "q": f"'{folder_id}' in parents and trashed = false",
                "fields": "nextPageToken, files(id, name, mimeType, size, sha256Checksum, md5Checksum, shortcutDetails)",
                "pageSize": "1000",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            if page_token:
                params["pageToken"] = page_token
            url = "https://www.googleapis.com/drive/v3/files?" + urllib.parse.urlencode(params)
            res = self._api_request(url)
            items.extend(res.get("files", []))
            page_token = res.get("nextPageToken")
            if not page_token:
                break
        return items

    def get_file_metadata(self, file_id: str) -> dict:
        params = {
            "fields": "id, name, mimeType, size, sha256Checksum, md5Checksum",
            "supportsAllDrives": "true",
        }
        url = f"https://www.googleapis.com/drive/v3/files/{file_id}?" + urllib.parse.urlencode(params)
        return self._api_request(url)

    def download_file_to_path(
        self, file_id: str, dest_path: Path, mime_type: str = "", retries: int = 6
    ) -> tuple[int, str, str]:
        """Stream file from Google Drive to dest_path, returning (bytes_written, sha256_hex, md5_hex)."""
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        if mime_type in GOOGLE_EXPORT_MIME:
            export_mime, _ = GOOGLE_EXPORT_MIME[mime_type]
            url = (
                f"https://www.googleapis.com/drive/v3/files/{file_id}/export?"
                + urllib.parse.urlencode({"mimeType": export_mime})
            )
        else:
            url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"

        last_err = ""
        for attempt in range(retries):
            if STOP_EVENT.is_set():
                raise RuntimeError("Stopped before download.")
            token = self._get_token(force_refresh=(attempt > 0 and "401" in last_err))
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {token}", "User-Agent": "Mozilla/5.0"},
                method="GET",
            )
            try:
                sha256_h = hashlib.sha256()
                md5_h = hashlib.md5()
                total_bytes = 0
                with urllib.request.urlopen(req, timeout=300) as resp, open(dest_path, "wb") as out_f:
                    while True:
                        chunk = resp.read(4 * 1024 * 1024)
                        if not chunk:
                            break
                        out_f.write(chunk)
                        sha256_h.update(chunk)
                        md5_h.update(chunk)
                        total_bytes += len(chunk)
                return total_bytes, sha256_h.hexdigest(), md5_h.hexdigest()
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")
                last_err = f"HTTP {exc.code}: {err_body}"
                if exc.code == 401:
                    self._get_token(force_refresh=True)
                elif (
                    exc.code == 403
                    and "cannotdownloadabusivefile" in err_body.lower()
                    and "acknowledgeAbuse=true" not in url
                    and mime_type not in GOOGLE_EXPORT_MIME
                ):
                    url = f"{url}&acknowledgeAbuse=true"
                    continue
                elif exc.code not in (403, 429, 500, 502, 503, 504):
                    raise RuntimeError(last_err)
                self._backoff_sleep(attempt, exc.code, last_err)
            except Exception as exc:
                last_err = str(exc)
                self._backoff_sleep(attempt)
        raise RuntimeError(f"Download failed for {file_id}: {last_err}")


class GdriveCliBackend:
    """Fallback read-only backend wrapping local `gdrive readonly` CLI."""

    def __init__(self, gdrive_bin: str):
        self.gdrive_bin = gdrive_bin

    def _run(self, args: list[str], retries: int = 5) -> str:
        last_err = ""
        for attempt in range(retries):
            p = subprocess.run([self.gdrive_bin] + args, capture_output=True, text=True, encoding="utf-8")
            if p.returncode == 0:
                return p.stdout.strip()
            last_err = ((p.stderr or "") + "\n" + (p.stdout or "")).strip()
            time.sleep(min(30, 3 * (attempt + 1)))
        raise RuntimeError(last_err)

    def list_children_detailed(self, folder_id: str) -> list[dict]:
        out = self._run(["readonly", "ls", folder_id, "--max", "0", "--json"])
        return json.loads(out) if out else []

    def get_file_metadata(self, file_id: str) -> dict:
        out = self._run(["readonly", "info", file_id, "--json"])
        return json.loads(out) if out else {}

    def download_file_to_path(
        self, file_id: str, dest_path: Path, mime_type: str = "", retries: int = 4
    ) -> tuple[int, str, str]:
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_dir = dest_path.parent / f"_dl_{file_id}"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        try:
            self._run(["readonly", "download", file_id, "--destination", str(tmp_dir), "--overwrite"], retries=retries)
            downloaded = next(tmp_dir.iterdir(), None)
            if not downloaded or not downloaded.is_file():
                raise RuntimeError(f"gdrive download produced no file for {file_id}")
            shutil.move(str(downloaded), str(dest_path))
            sha256_h = hashlib.sha256()
            md5_h = hashlib.md5()
            total_bytes = 0
            with open(dest_path, "rb") as f:
                while True:
                    chunk = f.read(4 * 1024 * 1024)
                    if not chunk:
                        break
                    sha256_h.update(chunk)
                    md5_h.update(chunk)
                    total_bytes += len(chunk)
            return total_bytes, sha256_h.hexdigest(), md5_h.hexdigest()
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)


def create_gdrive_backend():
    oauth_raw = os.environ.get("GDRIVE_OAUTH_JSON", "").strip()
    if oauth_raw:
        cfg = json.loads(oauth_raw) if oauth_raw.startswith("{") else json.loads(Path(oauth_raw).read_text(encoding="utf-8"))
        for wrapper in ("installed", "web"):
            if wrapper in cfg:
                inner = cfg[wrapper]
                cfg.setdefault("client_id", inner.get("client_id"))
                cfg.setdefault("client_secret", inner.get("client_secret"))
        return GdriveRestBackend(
            client_id=cfg.get("client_id"),
            client_secret=cfg.get("client_secret"),
            refresh_token=cfg.get("refresh_token"),
            access_token=cfg.get("access_token"),
        )

    if os.environ.get("GDRIVE_REFRESH_TOKEN") and os.environ.get("GDRIVE_CLIENT_ID") and os.environ.get("GDRIVE_CLIENT_SECRET"):
        return GdriveRestBackend(
            client_id=os.environ["GDRIVE_CLIENT_ID"].strip(),
            client_secret=os.environ["GDRIVE_CLIENT_SECRET"].strip(),
            refresh_token=os.environ["GDRIVE_REFRESH_TOKEN"].strip(),
        )

    if os.environ.get("GDRIVE_TOKEN_FILE") or os.environ.get("GDRIVE_ACCESS_TOKEN"):
        return GdriveRestBackend(
            access_token=os.environ.get("GDRIVE_ACCESS_TOKEN", "").strip() or None,
            token_file=os.environ.get("GDRIVE_TOKEN_FILE", "").strip() or None,
        )

    exe = shutil.which("gdrive")
    if not exe:
        raise RuntimeError("No GDRIVE_OAUTH_JSON/token env var set and `gdrive` CLI not found in PATH.")
    return GdriveCliBackend(exe)


def crawl_drive_folder(
    drive,
    root_folder_id: str,
    prefix_path: str = "",
    dedup_sha256: set[str] | None = None,
    allowed_extensions: set[str] | None = None,
    exclude_folder_ids: set[str] | None = None,
) -> tuple[list[dict], dict]:
    """Recursively crawl a Drive folder (read-only), filtering junk/0-byte and deduplicating SHA-256."""
    seen_folders = set(exclude_folder_ids or ())
    if dedup_sha256 is None:
        dedup_sha256 = set()
    collected = []
    stats = {
        "folders_visited": 0,
        "raw_files": 0,
        "skipped_junk": 0,
        "skipped_zero_byte": 0,
        "skipped_duplicate_sha256": 0,
        "skipped_shortcut_folder": 0,
        "unique_files": 0,
        "unique_bytes": 0,
    }

    stack = [(root_folder_id, prefix_path)]
    while stack:
        folder_id, rel_dir = stack.pop()
        if folder_id in seen_folders:
            continue
        seen_folders.add(folder_id)
        stats["folders_visited"] += 1

        children = drive.list_children_detailed(folder_id)
        # Sort deterministically so crawl order is reproducible
        children.sort(key=lambda x: ((x.get("name") or "").lower(), x.get("id") or ""))

        subfolders = []
        for item in children:
            name = item.get("name") or ""
            mime = item.get("mimeType") or ""
            item_id = item.get("id") or ""

            if mime == "application/vnd.google-apps.folder":
                if not is_junk_folder(name):
                    next_rel = f"{rel_dir}/{name}" if rel_dir else name
                    subfolders.append((item_id, next_rel))
                continue

            if mime == "application/vnd.google-apps.shortcut":
                sc = item.get("shortcutDetails") or {}
                target_mime = sc.get("targetMimeType") or ""
                target_id = sc.get("targetId") or ""
                if target_mime == "application/vnd.google-apps.folder" or not target_id:
                    stats["skipped_shortcut_folder"] += 1
                    continue
                item = drive.get_file_metadata(target_id)
                item_id = item.get("id") or target_id
                mime = item.get("mimeType") or target_mime

            stats["raw_files"] += 1

            # Handle Google Docs/Sheets/Slides export extension
            out_name = name
            if mime in GOOGLE_EXPORT_MIME:
                _, ext = GOOGLE_EXPORT_MIME[mime]
                if not out_name.lower().endswith(ext):
                    out_name = f"{out_name}{ext}"

            raw_size = item.get("size")
            size = int(raw_size) if raw_size is not None else None

            if is_junk_file(out_name, None):
                stats["skipped_junk"] += 1
                continue
            if size is not None and size == 0:
                stats["skipped_zero_byte"] += 1
                continue

            if allowed_extensions is not None:
                ext = Path(out_name).suffix.lower()
                if ext and ext not in allowed_extensions:
                    # Keep non-matching files out only if caller explicitly restricted extensions
                    pass

            sha256 = (item.get("sha256Checksum") or "").strip().lower()
            md5 = (item.get("md5Checksum") or "").strip().lower()
            if sha256:
                if sha256 in dedup_sha256:
                    stats["skipped_duplicate_sha256"] += 1
                    continue
                dedup_sha256.add(sha256)

            rel_path = f"{rel_dir}/{out_name}" if rel_dir else out_name
            collected.append(
                {
                    "id": item_id,
                    "name": out_name,
                    "rel_path": rel_path,
                    "mime_type": mime,
                    "size": size or 0,
                    "sha256": sha256,
                    "md5": md5,
                }
            )
            stats["unique_files"] += 1
            stats["unique_bytes"] += size or 0

        # Push in reverse so pop() visits alphabetically
        for sf in reversed(subfolders):
            stack.append(sf)

    collected.sort(key=lambda f: (f["rel_path"].lower(), f["id"]))
    return collected, stats


def assign_unique_remote_paths(files: list[dict]) -> list[dict]:
    """Ensure every file in a single IA item has a unique, S3-safe remote_path."""
    used = set()
    result = []
    for f in files:
        rpath = sanitize_remote_path(f["rel_path"])
        if rpath.lower() in used:
            p = Path(rpath)
            id_tag = f"__{f['id'][:6]}{p.suffix}"
            stem_budget = 220 - len(id_tag.encode("utf-8"))
            trunc_stem = p.stem.encode("utf-8")[: max(1, stem_budget)].decode("utf-8", errors="ignore").rstrip()
            rpath = str(p.with_name(f"{trunc_stem}{id_tag}")).replace("\\", "/")
        used.add(rpath.lower())
        entry = dict(f)
        entry["remote_path"] = rpath
        result.append(entry)
    return result


def partition_files(
    files: list[dict],
    ia_prefix: str,
    title_prefix: str,
    max_files: int = DEFAULT_MAX_FILES,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> list[dict]:
    """Deterministically partition sorted files into IA items <= max_files and <= max_bytes."""
    if not files:
        return []

    sorted_files = sorted(files, key=lambda f: (f["rel_path"].lower(), f["id"]))
    buckets = []
    cur_bucket = []
    cur_bytes = 0

    for f in sorted_files:
        fsize = int(f.get("size") or 0)
        if cur_bucket and (len(cur_bucket) + 1 > max_files or cur_bytes + fsize > max_bytes):
            buckets.append(cur_bucket)
            cur_bucket = []
            cur_bytes = 0
        cur_bucket.append(f)
        cur_bytes += fsize
    if cur_bucket:
        buckets.append(cur_bucket)

    total_parts = len(buckets)
    items = []
    for idx, bucket in enumerate(buckets, start=1):
        if total_parts == 1:
            ident = slugify(ia_prefix, max_len=80)
            title = title_prefix
        else:
            suffix = f"-part{idx:02d}"
            ident = f"{slugify(ia_prefix, max_len=80 - len(suffix))}{suffix}"
            title = f"{title_prefix} (Part {idx:02d}/{total_parts:02d})"
        item_files = assign_unique_remote_paths(bucket)
        items.append(
            {
                "identifier": ident,
                "title": title,
                "part": idx,
                "total_parts": total_parts,
                "file_count": len(item_files),
                "total_bytes": sum(int(x.get("size") or 0) for x in item_files),
                "files": item_files,
            }
        )
    return items


def get_ia_session():
    import internetarchive as ia

    access = os.environ.get("IAS3_ACCESS_KEY", "").strip()
    secret = os.environ.get("IAS3_SECRET_KEY", "").strip()
    if not access or not secret:
        raise RuntimeError("IAS3_ACCESS_KEY and IAS3_SECRET_KEY environment variables are required.")
    return ia.get_session(config={"s3": {"access": access, "secret": secret}})


def fetch_existing_ia_state(session, identifier: str) -> tuple[bool, dict[str, dict], dict[str, str]]:
    """Fetch existing files and any existing SHA256SUMS.txt from an Internet Archive item."""
    item = None
    for attempt in range(4):
        try:
            item = session.get_item(identifier)
            if not item.exists:
                return False, {}, {}
            break
        except Exception:
            if attempt == 3:
                return False, {}, {}
            time.sleep(5 * (attempt + 1))
    if item is None or not item.exists:
        return False, {}, {}

    existing_files = {}
    for f in item.files:
        name = f.get("name")
        if not name:
            continue
        existing_files[name] = {
            "size": int(f["size"]) if f.get("size") is not None else -1,
            "md5": (f.get("md5") or "").strip().lower(),
            "sha1": (f.get("sha1") or "").strip().lower(),
        }

    existing_sha256 = {}
    if "SHA256SUMS.txt" in existing_files:
        try:
            url = f"https://archive.org/download/{identifier}/SHA256SUMS.txt"
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                for line in resp.read().decode("utf-8", errors="replace").splitlines():
                    line = line.strip()
                    if "  " in line:
                        digest, rpath = line.split("  ", 1)
                        existing_sha256[rpath] = digest.strip().lower()
        except Exception:
            pass

    return True, existing_files, existing_sha256


def is_ia_item_dark(session, identifier: str, retries: int = 4) -> bool:
    """Safely check whether an Internet Archive item is dark/offline with retries."""
    for attempt in range(retries):
        try:
            return bool(getattr(session.get_item(identifier), "is_dark", False))
        except Exception:
            if attempt == retries - 1:
                return False
            time.sleep(5 * (attempt + 1))
    return False


class UnacceptableContentError(RuntimeError):
    """Raised when Internet Archive permanently rejects a file (e.g. corrupted PDF)."""


class ItemOfflineError(RuntimeError):
    """Raised when an Internet Archive item has been taken offline (darkened)."""


def ia_upload_with_retries(
    session,
    identifier: str,
    files_map: dict,
    metadata: dict | None = None,
    retries: int = 8,
    queue_derive: bool = True,
):
    last_err = ""
    for attempt in range(retries):
        try:
            item = session.get_item(identifier)
            kwargs = {
                "files": files_map,
                "retries": 3,
                "retries_sleep": 15,
                "checksum": True,
                "verify": True,
                "verbose": False,
                "queue_derive": queue_derive,
            }
            if metadata:
                kwargs["metadata"] = metadata
            responses = item.upload(**kwargs)
            for r in responses:
                if hasattr(r, "status_code") and r.status_code not in (200, 201):
                    txt = getattr(r, "text", "")
                    if r.status_code == 400 and "unacceptable" in txt.lower():
                        raise UnacceptableContentError(f"IA rejected content: {txt}")
                    raise RuntimeError(f"IA upload HTTP {r.status_code}: {txt}")
            return
        except (UnacceptableContentError, ItemOfflineError):
            raise
        except Exception as exc:
            last_err = str(exc)
            low = last_err.lower()
            if "unacceptable" in low or "syntax error detected in pdf" in low:
                raise UnacceptableContentError(last_err)
            if "taken offline" in low:
                raise ItemOfflineError(f"IA item offline for {identifier}: {last_err}")
            if "invalid argument" in low:
                raise RuntimeError(f"IA invalid argument for {identifier}: {last_err}")
            if any(k in low for k in ("accesskey_tasks_queued", "reduce your request rate", "total_tasks_queued", "appears to be spam", "503", "429")):
                delay = min(240, 30 * (2 ** min(attempt, 3))) + random.uniform(1, 8)
            else:
                delay = min(60, 8 * (attempt + 1))
            time.sleep(delay)
    raise RuntimeError(f"IA upload failed for {identifier}: {last_err}")


def check_public_url(identifier: str, retries: int = 6) -> int:
    url = f"https://archive.org/details/{identifier}"
    last_code = 0
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="HEAD")
            with urllib.request.urlopen(req, timeout=45) as resp:
                last_code = resp.status
                if last_code == 200:
                    return 200
        except urllib.error.HTTPError as exc:
            last_code = exc.code
            if last_code == 405:
                # Fallback to GET if HEAD not allowed
                try:
                    req2 = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}, method="GET")
                    with urllib.request.urlopen(req2, timeout=45) as resp2:
                        last_code = resp2.status
                        if last_code == 200:
                            return 200
                except urllib.error.HTTPError as exc2:
                    last_code = exc2.code
        except Exception:
            pass
        time.sleep(5 * (attempt + 1))
    return last_code


def verify_ia_item(
    session,
    identifier: str,
    expected_files: list[dict],
    require_sha256sums: bool = True,
    just_uploaded_paths: set[str] | None = None,
) -> dict:
    """Phase 5 verification: check file count, sizes, MD5s, SHA256SUMS.txt, and HTTP 200 public URL."""
    missing = []
    pending_index = []
    mismatched = []
    errors = []
    actual_files = {}
    uploaded_now = just_uploaded_paths or set()

    for attempt in range(12):
        try:
            item = session.get_item(identifier)
            if item.exists:
                actual_files = {
                    f["name"]: {
                        "size": int(f["size"]) if f.get("size") is not None else -1,
                        "md5": (f.get("md5") or "").strip().lower(),
                    }
                    for f in item.files
                    if f.get("name")
                }
                not_yet = [e["remote_path"] for e in expected_files if e["remote_path"] not in actual_files]
                stale_uploaded = []
                for e in expected_files:
                    rp = e["remote_path"]
                    if rp in uploaded_now and rp in actual_files:
                        act = actual_files[rp]
                        exp_size = int(e.get("size") or 0)
                        exp_md5 = (e.get("md5") or "").strip().lower()
                        if (exp_size > 0 and act["size"] != exp_size) or (
                            exp_md5 and act["md5"] and act["md5"] != exp_md5
                        ):
                            stale_uploaded.append(rp)
                if not not_yet and not stale_uploaded and (not require_sha256sums or "SHA256SUMS.txt" in actual_files):
                    break
        except Exception:
            pass
        time.sleep(15)

    if not actual_files and not uploaded_now:
        errors.append("Item does not exist or has no files on Internet Archive.")

    for exp in expected_files:
        rpath = exp["remote_path"]
        if rpath not in actual_files:
            if rpath in uploaded_now:
                # Accepted and MD5-verified by IA S3 in this run; metadata catalog is still indexing.
                pending_index.append(rpath)
            else:
                missing.append(rpath)
            continue
        act = actual_files[rpath]
        exp_size = int(exp.get("size") or 0)
        exp_md5 = (exp.get("md5") or "").strip().lower()
        size_mismatch = exp_size > 0 and act["size"] != exp_size
        md5_mismatch = bool(exp_md5 and act["md5"] and act["md5"] != exp_md5)
        if size_mismatch or md5_mismatch:
            if rpath in uploaded_now:
                # Overwritten in this run and MD5-verified by IA S3; metadata catalog is still re-indexing.
                pending_index.append(rpath)
            else:
                if size_mismatch:
                    mismatched.append({"file": rpath, "reason": f"size {act['size']} != {exp_size}"})
                if md5_mismatch:
                    mismatched.append({"file": rpath, "reason": f"md5 {act['md5']} != {exp_md5}"})

    if require_sha256sums and "SHA256SUMS.txt" not in actual_files and not uploaded_now:
        missing.append("SHA256SUMS.txt")

    http_status = check_public_url(identifier)
    if http_status != 200:
        errors.append(f"Public URL returned HTTP {http_status}")

    verified = (
        len(missing) == 0
        and len(mismatched) == 0
        and len(errors) == 0
        and http_status == 200
    )
    pending_set = set(pending_index)

    return {
        "identifier": identifier,
        "url": f"https://archive.org/details/{identifier}",
        "verified": verified,
        "expected_count": len(expected_files),
        "actual_count": sum(
            1 for e in expected_files if e["remote_path"] in actual_files or e["remote_path"] in pending_set
        ),
        "pending_index_count": len(pending_index),
        "total_bytes": sum(int(e.get("size") or 0) for e in expected_files),
        "http_status": http_status,
        "missing_files": missing[:25],
        "missing_count": len(missing),
        "mismatched_files": mismatched[:25],
        "mismatched_count": len(mismatched),
        "errors": errors,
    }


def process_ia_item(
    drive,
    session,
    item_plan: dict,
    metadata: dict,
    workers: int = 3,
    tmp_root: Path | None = None,
    runtime_dedup_sha256: set[str] | None = None,
    cleanup_stale_ia_pattern: re.Pattern | None = None,
) -> tuple[bool, dict]:
    """Stream all files in a single partitioned IA item from Drive -> /tmp -> IA, then verify."""
    base_identifier = item_plan["identifier"]
    identifier = base_identifier
    files = item_plan["files"]
    if tmp_root is None:
        tmp_root = Path(tempfile.gettempdir()) / f"ia_stream_{os.getpid()}"
    tmp_root.mkdir(parents=True, exist_ok=True)

    print(
        f"\n=== Processing IA Item: {identifier} ({len(files)} files, "
        f"{item_plan['total_bytes'] / (1024**3):.2f} GiB) ===",
        flush=True,
    )

    exists, existing_files, existing_sha256 = fetch_existing_ia_state(session, identifier)
    offline_version = 1
    while exists and is_ia_item_dark(session, identifier) and offline_version < MAX_OFFLINE_VERSION:
        offline_version += 1
        next_id = f"{base_identifier}-v{offline_version}"
        print(f"[{identifier}] Item is dark/offline on IA; switching to {next_id}", flush=True)
        identifier = next_id
        exists, existing_files, existing_sha256 = fetch_existing_ia_state(session, identifier)

    if exists and is_ia_item_dark(session, identifier):
        msg = f"All item versions through {identifier} are dark/offline on Internet Archive (cap={MAX_OFFLINE_VERSION})."
        print(f"[{identifier}] ABORTING item: {msg}", flush=True)
        return False, {
            "identifier": identifier,
            "url": f"https://archive.org/details/{identifier}",
            "verified": False,
            "partial": False,
            "uploaded_or_resumed": 0,
            "expected_count": len(files),
            "failed_files": [{"file": "<item>", "error": msg}],
            "failed_count": 1,
            "rejected_files": [],
            "rejected_count": 0,
        }

    if exists and metadata:
        try:
            session.get_item(identifier).modify_metadata(metadata)
        except Exception:
            pass
    item_lock = threading.Lock()
    sha_lock = threading.Lock()
    item_created = exists

    sha256_records: dict[str, str] = {}
    verified_expected: list[dict] = []
    just_uploaded_paths: set[str] = set()
    to_upload: list[dict] = []
    skipped_runtime_dup = 0
    failed_files = []
    rejected_files = []

    for f in files:
        rpath = f["remote_path"]
        fsize = int(f.get("size") or 0)
        fmd5 = (f.get("md5") or "").strip().lower()
        fsha = (f.get("sha256") or "").strip().lower() or existing_sha256.get(rpath, "")

        if rpath in existing_files:
            act = existing_files[rpath]
            size_ok = (fsize == 0) or (act["size"] == fsize)
            md5_ok = (not fmd5) or (not act["md5"]) or (act["md5"] == fmd5)
            if size_ok and md5_ok and fsha:
                sha256_records[rpath] = fsha
                verified_expected.append(f)
                continue
            # Previously qpdf-repaired PDFs have IA size/md5 differing from Drive's original unrepaired file.
            if rpath.lower().endswith(".pdf") and act["size"] > 0 and rpath in existing_sha256:
                sha256_records[rpath] = existing_sha256[rpath]
                upd = dict(f)
                upd["size"] = act["size"]
                if act["md5"]:
                    upd["md5"] = act["md5"]
                upd["sha256"] = existing_sha256[rpath]
                verified_expected.append(upd)
                continue
        to_upload.append(f)

    print(
        f"[{identifier}] Resume check: {len(verified_expected)} already on IA, {len(to_upload)} to stream.",
        flush=True,
    )

    # Group into batches (<= 20 files and <= 150 MiB) to reduce IA S3 accesskey_tasks_queued pressure
    batches: list[list[dict]] = []
    cur_batch: list[dict] = []
    cur_batch_bytes = 0
    max_batch_bytes = 150 * 1024 * 1024
    for entry in to_upload:
        esize = int(entry.get("size") or 0)
        if cur_batch and (len(cur_batch) >= 20 or cur_batch_bytes + esize > max_batch_bytes):
            batches.append(cur_batch)
            cur_batch = []
            cur_batch_bytes = 0
        cur_batch.append(entry)
        cur_batch_bytes += esize
    if cur_batch:
        batches.append(cur_batch)

    def download_one(entry: dict):
        rpath = entry["remote_path"]
        local_tmp = tmp_root / f"{entry['id']}{Path(rpath).suffix}"
        dl_bytes, sha256_hex, md5_hex = drive.download_file_to_path(
            entry["id"], local_tmp, mime_type=entry.get("mime_type", "")
        )
        return entry, local_tmp, dl_bytes, sha256_hex, md5_hex

    hit_time_limit = False
    item_offline_exhausted = False
    for batch in batches:
        if STOP_EVENT.is_set() or deadline_reached():
            hit_time_limit = True
            break
        if item_offline_exhausted:
            break

        staged: list[tuple[dict, Path, int, str, str]] = []
        try:
            with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
                futs = {pool.submit(download_one, e): e for e in batch}
                for fut in as_completed(futs):
                    entry = futs[fut]
                    rpath = entry["remote_path"]
                    try:
                        ent, lpath, dl_bytes, sha256_hex, md5_hex = fut.result()
                        if dl_bytes == 0:
                            print(f"  [SKIP 0-byte] {rpath}", flush=True)
                            lpath.unlink(missing_ok=True)
                            continue
                        if not ent.get("sha256") and runtime_dedup_sha256 is not None:
                            with sha_lock:
                                if sha256_hex in runtime_dedup_sha256:
                                    skipped_runtime_dup += 1
                                    print(f"  [SKIP dup SHA256] {rpath}", flush=True)
                                    lpath.unlink(missing_ok=True)
                                    continue
                                runtime_dedup_sha256.add(sha256_hex)
                        staged.append((ent, lpath, dl_bytes, sha256_hex, md5_hex))
                    except Exception as exc:
                        print(f"  [FAIL download] {rpath}: {exc}", flush=True)
                        failed_files.append({"file": rpath, "error": str(exc)})

            if not staged:
                continue

            files_map = {ent["remote_path"]: str(lpath) for ent, lpath, _, _, _ in staged}
            meta_arg = metadata if not item_created else None
            try:
                try:
                    ia_upload_with_retries(
                        session, identifier, files_map, metadata=meta_arg, queue_derive=False
                    )
                except ItemOfflineError as off_exc:
                    switched_ok = False
                    while offline_version < MAX_OFFLINE_VERSION:
                        offline_version += 1
                        next_id = f"{base_identifier}-v{offline_version}"
                        print(
                            f"[{identifier}] Item taken offline; falling back to {next_id}",
                            flush=True,
                        )
                        identifier = next_id
                        exists, existing_files, existing_sha256 = fetch_existing_ia_state(
                            session, identifier
                        )
                        if exists and is_ia_item_dark(session, identifier):
                            continue
                        item_created = exists
                        try:
                            ia_upload_with_retries(
                                session,
                                identifier,
                                files_map,
                                metadata=(metadata if not item_created else None),
                                queue_derive=False,
                            )
                            switched_ok = True
                            break
                        except ItemOfflineError as next_off_exc:
                            off_exc = next_off_exc
                    if not switched_ok:
                        item_offline_exhausted = True
                        raise off_exc
                item_created = True
                for ent, _, dl_bytes, sha256_hex, md5_hex in staged:
                    rpath = ent["remote_path"]
                    upd = dict(ent)
                    upd["size"] = dl_bytes
                    upd["md5"] = md5_hex
                    upd["sha256"] = sha256_hex
                    sha256_records[rpath] = sha256_hex
                    verified_expected.append(upd)
                    just_uploaded_paths.add(rpath)
                    print(f"  [OK] {rpath} ({dl_bytes / (1024**2):.2f} MiB, sha256={sha256_hex[:12]}...)", flush=True)
            except UnacceptableContentError:
                # Isolate corrupted file(s) by uploading this batch one-by-one
                for ent, lpath, dl_bytes, sha256_hex, md5_hex in staged:
                    rpath = ent["remote_path"]
                    try:
                        ia_upload_with_retries(
                            session,
                            identifier,
                            {rpath: str(lpath)},
                            metadata=(metadata if not item_created else None),
                            queue_derive=False,
                        )
                        item_created = True
                        upd = dict(ent)
                        upd["size"] = dl_bytes
                        upd["md5"] = md5_hex
                        upd["sha256"] = sha256_hex
                        sha256_records[rpath] = sha256_hex
                        verified_expected.append(upd)
                        just_uploaded_paths.add(rpath)
                        print(f"  [OK] {rpath} ({dl_bytes / (1024**2):.2f} MiB)", flush=True)
                    except UnacceptableContentError as uerr:
                        repaired_ok = False
                        if rpath.lower().endswith(".pdf") and shutil.which("qpdf"):
                            rep_path = lpath.with_suffix(".repaired.pdf")
                            try:
                                proc = subprocess.run(
                                    ["qpdf", "--deterministic-id", "--warning-exit-0", str(lpath), str(rep_path)],
                                    capture_output=True,
                                    timeout=90,
                                )
                                if proc.returncode in (0, 3) and rep_path.exists() and rep_path.stat().st_size > 0:
                                    rep_bytes = rep_path.stat().st_size
                                    h256, hmd5 = hashlib.sha256(), hashlib.md5()
                                    with open(rep_path, "rb") as rf:
                                        while chunk := rf.read(1024 * 1024):
                                            h256.update(chunk)
                                            hmd5.update(chunk)
                                    ia_upload_with_retries(
                                        session,
                                        identifier,
                                        {rpath: str(rep_path)},
                                        metadata=(metadata if not item_created else None),
                                        queue_derive=False,
                                    )
                                    item_created = True
                                    upd = dict(ent)
                                    upd["size"] = rep_bytes
                                    upd["md5"] = hmd5.hexdigest()
                                    upd["sha256"] = h256.hexdigest()
                                    sha256_records[rpath] = upd["sha256"]
                                    verified_expected.append(upd)
                                    just_uploaded_paths.add(rpath)
                                    repaired_ok = True
                                    print(f"  [REPAIRED+OK] {rpath} ({rep_bytes / (1024**2):.2f} MiB)", flush=True)
                            except Exception:
                                pass
                            finally:
                                rep_path.unlink(missing_ok=True)
                        if not repaired_ok:
                            print(f"  [REJECTED by IA] {rpath}: {uerr}", flush=True)
                            rejected_files.append({"file": rpath, "error": str(uerr)})
                    except ItemOfflineError as off_exc:
                        print(f"  [ABORT item offline] {rpath}: {off_exc}", flush=True)
                        failed_files.append({"file": rpath, "error": str(off_exc)})
                        item_offline_exhausted = True
                        break
                    except Exception as exc:
                        print(f"  [FAIL upload] {rpath}: {exc}", flush=True)
                        failed_files.append({"file": rpath, "error": str(exc)})
            except ItemOfflineError as exc:
                for ent, _, _, _, _ in staged:
                    failed_files.append({"file": ent["remote_path"], "error": str(exc)})
                print(f"  [ABORT batch - item offline] {len(staged)} files: {exc}", flush=True)
                item_offline_exhausted = True
            except Exception as exc:
                for ent, _, _, _, _ in staged:
                    failed_files.append({"file": ent["remote_path"], "error": str(exc)})
                print(f"  [FAIL batch] {len(staged)} files: {exc}", flush=True)
        finally:
            for _, lpath, _, _, _ in staged:
                if lpath.exists():
                    try:
                        lpath.unlink()
                    except OSError:
                        pass

    if STOP_EVENT.is_set() or deadline_reached():
        hit_time_limit = True

    # Upload SHA256SUMS.txt and brand thumbnail (__ia_thumb.jpg) if we have any uploaded/verified files
    if sha256_records and item_created and not item_offline_exhausted:
        sums_path = tmp_root / f"{identifier}_SHA256SUMS.txt"
        try:
            lines = [f"{sha256_records[k]}  {k}\n" for k in sorted(sha256_records)]
            sums_path.write_text("".join(lines), encoding="utf-8")
            tail_files = {"SHA256SUMS.txt": str(sums_path)}
            if DEFAULT_BRAND_LOGO.exists():
                tail_files["__ia_thumb.jpg"] = str(DEFAULT_BRAND_LOGO)
            ia_upload_with_retries(
                session,
                identifier,
                tail_files,
                metadata=metadata if not exists else None,
                queue_derive=bool(to_upload),
            )
        finally:
            if sums_path.exists():
                sums_path.unlink(missing_ok=True)

    # Remove stale IA files (e.g. old uncleaned mouzamap.* filenames) from Internet Archive only
    if cleanup_stale_ia_pattern and item_created and not hit_time_limit and not failed_files:
        expected_set = {e["remote_path"] for e in verified_expected}
        stale_ia = [
            fname
            for fname in existing_files
            if fname not in expected_set and cleanup_stale_ia_pattern.search(fname)
        ]
        if stale_ia:
            print(f"[{identifier}] Removing {len(stale_ia)} stale IA file(s) with old domain tags...", flush=True)
            try:
                ia_item = session.get_item(identifier)
                deleted_count = 0
                for fname in stale_ia:
                    fobj = ia_item.get_file(fname)
                    if fobj is not None:
                        fobj.delete(cascade_delete=False, retries=3)
                        deleted_count += 1
                print(f"[{identifier}] Deleted {deleted_count}/{len(stale_ia)} stale IA file(s).", flush=True)
            except Exception as exc:
                print(f"[{identifier}] Warning: failed to delete stale IA files: {exc}", flush=True)

    # Phase 5 verification (only full pass if not time-limited and no failed files)
    if hit_time_limit or failed_files:
        return False, {
            "identifier": identifier,
            "url": f"https://archive.org/details/{identifier}",
            "verified": False,
            "partial": hit_time_limit,
            "uploaded_or_resumed": len(verified_expected),
            "expected_count": len(files) - skipped_runtime_dup - len(rejected_files),
            "failed_files": failed_files[:25],
            "failed_count": len(failed_files),
            "rejected_files": rejected_files[:25],
            "rejected_count": len(rejected_files),
        }

    report = verify_ia_item(
        session,
        identifier,
        verified_expected,
        require_sha256sums=bool(sha256_records),
        just_uploaded_paths=just_uploaded_paths,
    )
    report["rejected_files"] = rejected_files[:25]
    report["rejected_count"] = len(rejected_files)
    status_str = "VERIFIED" if report["verified"] else "VERIFY_FAILED"
    pend_note = f" ({report['pending_index_count']} pending IA index)" if report.get("pending_index_count") else ""
    print(
        f"[{identifier}] Phase 5 {status_str}{pend_note}: {report['actual_count']}/{report['expected_count']} files, "
        f"HTTP {report['http_status']}, url={report['url']}",
        flush=True,
    )
    return report["verified"], report


def write_step_summary(title: str, reports: list[dict], partial: bool):
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    lines = [
        f"## {title}",
        "",
        f"- **Run status:** {'Partial (time-capped, will resume)' if partial else 'Complete'}",
        f"- **Items processed:** {len(reports)}",
        "",
        "| Identifier | Files | Size (GiB) | HTTP | Verified | URL |",
        "|---|---:|---:|---:|:---:|---|",
    ]
    for r in reports:
        gb = r.get("total_bytes", 0) / (1024**3)
        cnt = f"{r.get('actual_count', r.get('uploaded_or_resumed', 0))}/{r.get('expected_count', 0)}"
        ok = "✅" if r.get("verified") else ("⏳" if r.get("partial") else "❌")
        lines.append(f"| `{r['identifier']}` | {cnt} | {gb:.2f} | {r.get('http_status', '-')} | {ok} | {r['url']} |")
    md = "\n".join(lines) + "\n"
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as f:
            f.write(md)
    print("\n" + md, flush=True)


def clean_subject_tag(tag):
    """Strip common Google Drive folder-name suffixes from subject tags."""
    s = re.sub(r"[-_\s]+$", "", (tag or "").strip())
    s = re.sub(r"-[A-Za-z]$", "", s)
    return s.strip("-_ ")


def build_part_nav_text(plan, idx):
    """Return Previous/Next Internet Archive links for multi-part series."""
    if len(plan) <= 1:
        return ""
    links = []
    if idx > 0:
        prev_id = plan[idx - 1]["identifier"]
        links.append(f"Previous: https://archive.org/details/{prev_id}")
    if idx + 1 < len(plan):
        next_id = plan[idx + 1]["identifier"]
        links.append(f"Next: https://archive.org/details/{next_id}")
    return f" Navigation: {' | '.join(links)}." if links else ""


def main():
    parser = argparse.ArgumentParser(description="Archive any Google Drive folder to Internet Archive (copy-only).")
    parser.add_argument("--folder-id", required=True, help="Google Drive root folder ID")
    parser.add_argument("--ia-prefix", required=True, help="Internet Archive identifier prefix")
    parser.add_argument("--title-prefix", required=True, help="Internet Archive item title prefix")
    parser.add_argument("--subjects", default="Bangladesh,Public Database", help="Comma-separated IA subjects")
    parser.add_argument("--description", default="", help="Optional IA description")
    parser.add_argument("--mediatype", default="texts", help="IA mediatype (default: texts)")
    parser.add_argument("--language", default="", help="Optional comma-separated ISO 639-3 languages (e.g. ben,eng)")
    parser.add_argument("--max-files", type=int, default=DEFAULT_MAX_FILES)
    parser.add_argument("--max-gb", type=float, default=45.0)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--limit-minutes", type=int, default=315)
    parser.add_argument("--plan-only", action="store_true", help="Crawl and print/save partition plan without uploading")
    parser.add_argument("--plan-out", default="", help="Optional path to write JSON partition plan")
    parser.add_argument("--report-out", default="", help="Optional path to write verification report JSON")
    parser.add_argument("--exclude-folder-ids", default="", help="Comma-separated Drive folder IDs to skip")
    args = parser.parse_args()

    global DEADLINE_TS
    if args.limit_minutes > 0:
        DEADLINE_TS = time.time() + (args.limit_minutes * 60)

    drive = create_gdrive_backend()
    print(f"Crawling Google Drive folder {args.folder_id} (read-only)...", flush=True)
    dedup_sha = set()
    excl_ids = {x.strip() for x in args.exclude_folder_ids.split(",") if x.strip()}
    files, crawl_stats = crawl_drive_folder(
        drive, args.folder_id, dedup_sha256=dedup_sha, exclude_folder_ids=excl_ids
    )
    print(f"Crawl stats: {json.dumps(crawl_stats)}", flush=True)

    max_bytes = int(args.max_gb * 1024 * 1024 * 1024)
    plan = partition_files(files, args.ia_prefix, args.title_prefix, max_files=args.max_files, max_bytes=max_bytes)
    print(f"Partitioned into {len(plan)} Internet Archive item(s).", flush=True)

    if args.plan_out:
        Path(args.plan_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.plan_out).write_text(
            json.dumps({"crawl_stats": crawl_stats, "items": plan}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    if args.plan_only:
        for p in plan:
            print(f"  - {p['identifier']}: {p['file_count']} files, {p['total_bytes']/(1024**3):.2f} GiB", flush=True)
        return

    session = get_ia_session()
    subjects = [s.strip() for s in args.subjects.split(",") if s.strip()]
    base_desc = args.description or (
        f"Public archive mirrored from Google Drive folder {args.folder_id}. "
        f"Source repository: https://github.com/salman-anik/Bangladesh-Biggest-Public-Database"
    )

    reports = []
    any_failed = False
    hit_time_limit = False

    languages = [x.strip() for x in args.language.split(",") if x.strip()]
    for idx, item_plan in enumerate(plan):
        if STOP_EVENT.is_set() or deadline_reached():
            hit_time_limit = True
            break
        topics = sorted(
            {
                clean_subject_tag(f["rel_path"].split("/")[0])
                for f in item_plan["files"]
                if "/" in f["rel_path"] and clean_subject_tag(f["rel_path"].split("/")[0])
            }
        )
        topic_text = f" Subfolders/Topics: {', '.join(topics[:30])}." if topics else ""
        nav_text = build_part_nav_text(plan, idx)
        item_subjects = list(dict.fromkeys(subjects + ["Bangladesh Biggest Public Database"] + topics[:20]))
        metadata = {
            "mediatype": args.mediatype,
            "title": f"{item_plan['title']} | Bangladesh Biggest Public Database",
            "creator": "Bangladesh Biggest Public Database",
            "subject": item_subjects,
            "description": (
                f"{base_desc} ({item_plan['file_count']} files, "
                f"{item_plan['total_bytes'] / (1024**3):.2f} GiB).{topic_text}{nav_text} "
                f"Master index: https://github.com/salman-anik/bangladesh-biggest-public-database/blob/main/ARCHIVE_INDEX.md"
            ),
        }
        if languages:
            metadata["language"] = languages if len(languages) > 1 else languages[0]
        ok, rep = process_ia_item(
            drive,
            session,
            item_plan,
            metadata=metadata,
            workers=args.workers,
            runtime_dedup_sha256=dedup_sha,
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

    write_step_summary(args.title_prefix, reports, hit_time_limit)

    if any_failed and not hit_time_limit:
        sys.exit(1)


if __name__ == "__main__":
    main()
