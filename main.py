import hashlib
import json
import os
import platform
import re
import sys
import time
import urllib.parse
from datetime import datetime, timedelta

import requests
from tqdm import tqdm

# Paths and external service endpoints
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config_movies.json")
TEMP_LOG_FILENAME = ".mf_download.log"

CINEMETA_BASE = "https://v3-cinemeta.strem.io"
TORRENTIO_BASE = "https://torrentio.strem.fun"
STREMIO_LOCAL_SERVER = "http://127.0.0.1:11470"

# Chunk sizing bounds used to limit wasted re-downloads on dropped connections
MAX_CHUNK_BYTES = 10 * 1024 ** 3   # 10 GB maximum per chunk
MIN_CHUNK_BYTES = 1 * 1024 ** 2    # 1 MB minimum per chunk when splitting smaller files

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}


# ---------------------------------------------------------------------------
# Configuration, Movie Tracking & Temporary Session Logging
# ---------------------------------------------------------------------------

def load_config():
    """Load settings and tracked movie statuses from config_movies.json."""
    default_cfg = {
        "plex_url": "http://127.0.0.1:32400",
        "plex_token": "",
        "library_root": "",
        "movies": {},
    }
    if not os.path.exists(CONFIG_FILE):
        return default_cfg

    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict):
            default_cfg.update(loaded)
            if not isinstance(default_cfg.get("movies"), dict):
                default_cfg["movies"] = {}
    except Exception:
        pass

    return default_cfg


def save_config(config_data):
    """Persist settings and tracked movie statuses next to the script."""
    os.makedirs(SCRIPT_DIR, exist_ok=True)
    payload = {
        "plex_url": config_data.get("plex_url", "http://127.0.0.1:32400"),
        "plex_token": config_data.get("plex_token", ""),
        "library_root": config_data.get("library_root", ""),
        "movies": config_data.get("movies", {}) if isinstance(config_data.get("movies"), dict) else {},
    }
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=4)
    except PermissionError:
        print("[-] Warning: Permission denied when saving config_movies.json.")
    except Exception as e:
        print(f"[-] Could not save config file: {e}")


def update_movie_status(config_data, folder_name, status, extra=None):
    """Update a movie's completion status in config_movies.json immediately."""
    movies_map = config_data.setdefault("movies", {})
    entry = movies_map.get(folder_name, {})
    if not isinstance(entry, dict):
        entry = {}

    entry["status"] = status
    entry["updated_at"] = datetime.now().isoformat(timespec="seconds")
    if isinstance(extra, dict):
        entry.update(extra)

    movies_map[folder_name] = entry
    save_config(config_data)


def display_tracked_movies(config_data):
    """Print tracked movies from settings in '[movie - (status)]' format."""
    movies_map = config_data.get("movies", {})
    if not movies_map:
        return

    print("\n[+] Tracked Movies in Settings:")
    for movie_label, info in movies_map.items():
        status = info.get("status", "Unknown") if isinstance(info, dict) else str(info)
        print(f"  [{movie_label} - ({status})]")


def write_temp_log(log_path, message):
    """Append a timestamped message to the per-movie temporary log file."""
    if not log_path:
        return
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
        with open(log_path, "a", encoding="utf-8") as lf:
            lf.write(f"[{timestamp}] {message}\n")
    except Exception:
        pass


def remove_temp_log(log_path):
    """Remove the temporary log file after a download completes cleanly."""
    if log_path and os.path.exists(log_path):
        try:
            os.remove(log_path)
            print(f"[✓] Removed temporary log file: {os.path.basename(log_path)}")
        except Exception as e:
            print(f"[!] Warning: Could not delete temporary log '{log_path}': {e}")


# ---------------------------------------------------------------------------
# Stremio, Cinemeta, Torrentio & Plex Helpers
# ---------------------------------------------------------------------------

def check_stremio_connection():
    """Return True if Stremio's local streaming server is reachable."""
    try:
        requests.get(f"{STREMIO_LOCAL_SERVER}/", timeout=2)
        return True
    except Exception:
        return False


def search_movie(query):
    """Search Cinemeta for a movie and return the top matching metadata item."""
    encoded_query = urllib.parse.quote(query)
    url = f"{CINEMETA_BASE}/catalog/movie/top/search={encoded_query}.json"
    response = requests.get(url, headers=HEADERS, timeout=10)
    response.raise_for_status()
    metas = response.json().get("metas", [])
    return metas[0] if metas else None


def get_movie_metadata(imdb_id):
    """Fetch detailed movie metadata from Cinemeta by IMDb ID."""
    url = f"{CINEMETA_BASE}/meta/movie/{imdb_id}.json"
    response = requests.get(url, headers=HEADERS, timeout=10)
    response.raise_for_status()
    return response.json().get("meta", {})


def get_movie_streams(imdb_id):
    """Fetch available stream candidates from Torrentio for a given IMDb ID."""
    url = f"{TORRENTIO_BASE}/stream/movie/{imdb_id}.json"
    try:
        response = requests.get(url, headers=HEADERS, timeout=10)
        response.raise_for_status()
        return response.json().get("streams", [])
    except Exception as e:
        print(f"[-] Error fetching streams for movie {imdb_id}: {e}")
        return []


def get_stremio_watched_movies():
    """Return a set of IMDb IDs marked watched in Stremio's local library.json."""
    watched_set = set()
    home = os.path.expanduser("~")
    system = platform.system()

    if system == "Windows":
        library_path = os.path.join(
            home, "AppData", "Roaming", "stremio-server", "stremio-data", "library.json"
        )
    elif system == "Darwin":
        library_path = os.path.join(
            home, "Library", "Application Support", "stremio-server", "stremio-data", "library.json"
        )
    else:
        library_path = os.path.join(home, ".stremio-server", "stremio-data", "library.json")

    if not os.path.exists(library_path):
        return watched_set

    try:
        with open(library_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        items = data if isinstance(data, list) else data.values()
        for item in items:
            if isinstance(item, dict) and item.get("type") == "movie":
                imdb_id = item.get("_id") or item.get("id")
                state = item.get("state", {})
                if imdb_id and (state.get("flaggedWatched") or state.get("timesWatched", 0) > 0):
                    watched_set.add(imdb_id)
    except Exception:
        pass

    return watched_set


def get_plex_watched_movies(plex_url, plex_token):
    """Return a set of IMDb IDs watched or partially played on the Plex server."""
    watched_set = set()
    if not plex_url or not plex_token:
        return watched_set

    try:
        headers = {"X-Plex-Token": plex_token, "Accept": "application/json"}
        sections_url = f"{plex_url.rstrip('/')}/library/sections"
        res = requests.get(sections_url, headers=headers, timeout=5)
        if res.status_code != 200:
            return watched_set

        sections = res.json().get("MediaContainer", {}).get("Directory", [])
        for section in sections:
            if section.get("type") != "movie":
                continue
            sec_id = section.get("key")
            all_movies_url = f"{plex_url.rstrip('/')}/library/sections/{sec_id}/all?type=1"
            movies_res = requests.get(all_movies_url, headers=headers, timeout=5)
            if movies_res.status_code != 200:
                continue

            movies = movies_res.json().get("MediaContainer", {}).get("Metadata", [])
            for movie in movies:
                view_count = movie.get("viewCount", 0)
                view_offset = movie.get("viewOffset", 0)
                if view_count <= 0 and view_offset <= 0:
                    continue
                for guid in movie.get("Guid", []):
                    g_id = guid.get("id", "")
                    if g_id.startswith("imdb://"):
                        watched_set.add(g_id.replace("imdb://", ""))
    except Exception:
        pass

    return watched_set


def get_plex_library_folders(plex_url, plex_token):
    """Return folder paths configured for movie libraries in Plex."""
    paths = []
    if not plex_url or not plex_token:
        return paths

    try:
        headers = {"X-Plex-Token": plex_token, "Accept": "application/json"}
        url = f"{plex_url.rstrip('/')}/library/sections"
        res = requests.get(url, headers=headers, timeout=5)
        if res.status_code == 200:
            sections = res.json().get("MediaContainer", {}).get("Directory", [])
            for sec in sections:
                if sec.get("type") == "movie":
                    for loc in sec.get("Location", []):
                        path = loc.get("path")
                        if path and path not in paths:
                            paths.append(path)
    except Exception:
        pass

    return paths


def trigger_plex_refresh(plex_url, plex_token):
    """Trigger a library scan across all Plex sections."""
    if not plex_url or not plex_token:
        return False

    try:
        headers = {"X-Plex-Token": plex_token, "Accept": "application/json"}
        refresh_url = f"{plex_url.rstrip('/')}/library/sections/all/refresh"
        res = requests.get(refresh_url, headers=headers, timeout=10)
        if res.status_code in (200, 204):
            print("[Plex] Successfully triggered universal library scan & refresh.")
            return True
    except Exception:
        pass

    return False


# ---------------------------------------------------------------------------
# Chunk Scanning, Integrity Verification, Download & Stitching
# ---------------------------------------------------------------------------

def is_chunk_part_file(filename):
    """Return True if filename is a legacy '.part' or numbered '.partNNN' file."""
    return filename.endswith(".part") or re.search(r"\.part\d+$", filename) is not None


def scan_movie_folder_for_parts(movie_dir):
    """Scan a movie folder for chunk files and migrate any legacy '.part' to '.part000'."""
    os.makedirs(movie_dir, exist_ok=True)
    numbered_chunks = []
    legacy_parts = []

    try:
        for entry in sorted(os.listdir(movie_dir)):
            full_path = os.path.join(movie_dir, entry)
            if not os.path.isfile(full_path):
                continue
            match = re.match(r"^(?P<base>.+)\.part(?P<idx>\d+)$", entry)
            if match:
                numbered_chunks.append((int(match.group("idx")), match.group("base"), full_path))
            elif entry.endswith(".part"):
                legacy_parts.append(full_path)
    except Exception:
        pass

    if legacy_parts and not numbered_chunks:
        for leg_path in legacy_parts:
            migrated_path = f"{leg_path}000"
            if not os.path.exists(migrated_path):
                try:
                    os.rename(leg_path, migrated_path)
                    base_name = os.path.basename(leg_path)[:-5]
                    numbered_chunks.append((0, base_name, migrated_path))
                    print(
                        f"[*] Migrated legacy part file '{os.path.basename(leg_path)}' "
                        f"-> '{os.path.basename(migrated_path)}'."
                    )
                except Exception:
                    pass

    numbered_chunks.sort(key=lambda item: item[0])
    return numbered_chunks


def clean_orphan_part_files(library_root):
    """Remove stale '.part' and '.partNNN' files older than 24 hours."""
    if not os.path.exists(library_root):
        return

    try:
        now = datetime.now()
        for root, _, files in os.walk(library_root):
            for file in files:
                if is_chunk_part_file(file):
                    part_path = os.path.join(root, file)
                    modified_at = datetime.fromtimestamp(os.path.getmtime(part_path))
                    if now - modified_at > timedelta(hours=24):
                        try:
                            os.remove(part_path)
                        except PermissionError:
                            pass
    except Exception:
        pass


def compute_chunk_size(total_size):
    """Return chunk size capped at 10 GB (1/8th of total size when known)."""
    if total_size and total_size > 0:
        eighth = total_size // 8
        return min(MAX_CHUNK_BYTES, max(MIN_CHUNK_BYTES, eighth))
    return MAX_CHUNK_BYTES


def get_chunk_part_path(dest_path, chunk_index):
    """Build the path for chunk N, e.g., '<dest>.part000'."""
    return f"{dest_path}.part{chunk_index:03d}"


def verify_file_integrity(file_path, expected_size=None, chunk_size=4 * 1024 * 1024, show_progress=True, log_path=None):
    """Read an entire file from disk to verify byte count, readability, and SHA-256."""
    if not os.path.exists(file_path):
        msg = f"Integrity check failed: '{os.path.basename(file_path)}' does not exist."
        print(f"[-] {msg}")
        write_temp_log(log_path, msg)
        return False

    actual_size = os.path.getsize(file_path)
    if actual_size == 0:
        msg = f"Integrity check failed: '{os.path.basename(file_path)}' is empty (0 bytes)."
        print(f"[-] {msg}")
        write_temp_log(log_path, msg)
        return False

    if expected_size is not None and expected_size > 0 and actual_size != expected_size:
        msg = (
            f"Integrity check failed for '{os.path.basename(file_path)}': "
            f"size {actual_size} != expected {expected_size}."
        )
        print(f"[-] {msg}")
        write_temp_log(log_path, msg)
        return False

    hasher = hashlib.sha256()
    bytes_read = 0
    filename = os.path.basename(file_path)

    try:
        with open(file_path, "rb") as f:
            with tqdm(
                desc=f"Verifying {filename}",
                total=actual_size,
                unit="B",
                unit_scale=True,
                unit_divisor=1024,
                leave=True,
                mininterval=1.0,
                disable=not show_progress,
            ) as bar:
                while True:
                    chunk = f.read(chunk_size)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    bytes_read += len(chunk)
                    bar.update(len(chunk))

        if bytes_read != actual_size:
            msg = f"Integrity check failed for '{filename}': incomplete read ({bytes_read}/{actual_size} bytes)."
            print(f"[-] {msg}")
            write_temp_log(log_path, msg)
            return False

        if expected_size is not None and expected_size > 0 and bytes_read != expected_size:
            msg = f"Integrity check failed for '{filename}': final byte count {bytes_read} != expected {expected_size}."
            print(f"[-] {msg}")
            write_temp_log(log_path, msg)
            return False

        digest = hasher.hexdigest()
        msg = f"Integrity verified for '{filename}' ({bytes_read / (1024 ** 2):.2f} MB) | SHA-256: {digest[:16]}..."
        print(f"[✓] {msg}")
        write_temp_log(log_path, msg)
        return True
    except Exception as e:
        msg = f"Integrity check error while reading '{filename}': {e}"
        print(f"[-] {msg}")
        write_temp_log(log_path, msg)
        return False


def stitch_chunk_files(chunk_paths, dest_path, expected_total_size=None, copy_chunk_size=4 * 1024 * 1024, log_path=None):
    """Concatenate verified chunks into dest_path, verify the final file, and remove chunks."""
    assembled_temp = dest_path + ".assembling"
    filename = os.path.basename(dest_path)

    try:
        total_chunk_bytes = sum(os.path.getsize(p) for p in chunk_paths if os.path.exists(p))
        msg = f"Stitching {len(chunk_paths)} verified chunk(s) into '{filename}'..."
        print(f"\n[*] {msg}")
        write_temp_log(log_path, msg)

        with open(assembled_temp, "wb") as out_f, tqdm(
            desc=f"Stitching {filename}",
            total=total_chunk_bytes if total_chunk_bytes > 0 else None,
            unit="B",
            unit_scale=True,
            unit_divisor=1024,
            leave=True,
            mininterval=1.0,
        ) as bar:
            for idx, c_path in enumerate(chunk_paths):
                if not os.path.exists(c_path):
                    raise FileNotFoundError(f"Missing verified chunk file: {c_path}")
                write_temp_log(log_path, f"Appending chunk {idx}: {os.path.basename(c_path)}")
                with open(c_path, "rb") as in_f:
                    while True:
                        buf = in_f.read(copy_chunk_size)
                        if not buf:
                            break
                        out_f.write(buf)
                        bar.update(len(buf))

        final_expected = (
            expected_total_size if (expected_total_size and expected_total_size > 0) else total_chunk_bytes
        )
        if not verify_file_integrity(assembled_temp, expected_size=final_expected, log_path=log_path):
            raise IOError("Assembled file failed final integrity check.")

        if os.path.exists(dest_path):
            try:
                os.remove(dest_path)
            except Exception:
                pass
        os.rename(assembled_temp, dest_path)
        write_temp_log(log_path, f"Moved assembled file into place: {dest_path}")

        for c_path in chunk_paths:
            try:
                if os.path.exists(c_path):
                    os.remove(c_path)
            except Exception as e:
                warn_msg = f"Could not remove chunk file '{os.path.basename(c_path)}': {e}"
                print(f"[!] Warning: {warn_msg}")
                write_temp_log(log_path, warn_msg)

        print(f"[✓] All chunks stitched and verified: {filename}")
        write_temp_log(log_path, f"Stitching complete for '{filename}'.")
        return True

    except Exception as e:
        err_msg = f"Error stitching chunks into '{filename}': {e}"
        print(f"[-] {err_msg}")
        write_temp_log(log_path, err_msg)
        if os.path.exists(assembled_temp):
            try:
                os.remove(assembled_temp)
            except Exception:
                pass
        return False


def _download_single_chunk(
    stream_url,
    chunk_path,
    chunk_index,
    start_byte,
    chunk_target_bytes,
    known_total_size,
    block_size=1024 * 1024,
    log_path=None,
):
    """Download and verify a single chunk file, resuming if partial data exists."""
    end_byte = None
    if known_total_size and known_total_size > 0:
        end_byte = min(known_total_size - 1, start_byte + chunk_target_bytes - 1)
        expected_chunk_len = end_byte - start_byte + 1
    else:
        expected_chunk_len = chunk_target_bytes

    # Reuse already-complete chunks after verifying integrity on disk.
    if os.path.exists(chunk_path):
        current_len = os.path.getsize(chunk_path)
        if known_total_size and known_total_size > 0 and current_len == expected_chunk_len:
            if verify_file_integrity(chunk_path, expected_size=expected_chunk_len, log_path=log_path):
                return True, known_total_size, False
            warn = f"Chunk #{chunk_index} failed integrity check; re-downloading chunk..."
            print(f"[!] {warn}")
            write_temp_log(log_path, warn)
            os.remove(chunk_path)
        elif current_len > expected_chunk_len:
            warn = f"Chunk #{chunk_index} larger than expected; re-downloading chunk..."
            print(f"[!] {warn}")
            write_temp_log(log_path, warn)
            os.remove(chunk_path)

    existing_size = os.path.getsize(chunk_path) if os.path.exists(chunk_path) else 0
    if existing_size >= expected_chunk_len and (known_total_size and known_total_size > 0):
        if verify_file_integrity(chunk_path, expected_size=expected_chunk_len, log_path=log_path):
            return True, known_total_size, False
        os.remove(chunk_path)
        existing_size = 0

    req_headers = HEADERS.copy()
    req_start = start_byte + existing_size

    if end_byte is not None:
        if req_start > end_byte:
            return True, known_total_size, False
        req_headers["Range"] = f"bytes={req_start}-{end_byte}"
    elif existing_size > 0:
        req_headers["Range"] = f"bytes={req_start}-"

    if existing_size > 0:
        msg = f"Resuming chunk #{chunk_index} ({os.path.basename(chunk_path)}) from {existing_size / (1024 ** 2):.2f} MB..."
        print(f"[*] {msg}")
        write_temp_log(log_path, msg)
    else:
        msg = (
            f"Downloading chunk #{chunk_index} -> {os.path.basename(chunk_path)} "
            f"(target up to {expected_chunk_len / (1024 ** 2):.2f} MB)..."
        )
        print(f"[*] {msg}")
        write_temp_log(log_path, msg)

    response = requests.get(stream_url, headers=req_headers, stream=True, timeout=30)

    if response.status_code == 206:
        mode = "ab"
        content_range = response.headers.get("content-range", "")
        if "/" in content_range:
            total_part = content_range.split("/")[-1].strip()
            if total_part.isdigit():
                known_total_size = int(total_part)
                end_byte = min(known_total_size - 1, start_byte + chunk_target_bytes - 1)
                expected_chunk_len = end_byte - start_byte + 1
    elif response.status_code == 200:
        # Fallback when a server ignores Range headers: write from start and skip bytes already held.
        mode = "ab" if existing_size > 0 else "wb"
        cl = response.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > 0 and not known_total_size:
            known_total_size = int(cl)
            end_byte = min(known_total_size - 1, start_byte + chunk_target_bytes - 1)
            expected_chunk_len = end_byte - start_byte + 1
    else:
        response.raise_for_status()

    bytes_to_skip = req_start if (response.status_code == 200 and req_start > 0) else 0
    skipped = 0
    reached_end_of_stream = False

    last_check_time = time.time()
    last_check_bytes = existing_size
    stall_counter = 0

    with open(chunk_path, mode) as f, tqdm(
        desc=os.path.basename(chunk_path),
        total=expected_chunk_len,
        initial=existing_size,
        unit="B",
        unit_scale=True,
        unit_divisor=1024,
        leave=True,
        mininterval=1.0,
    ) as bar:
        for raw_chunk in response.iter_content(chunk_size=block_size):
            if not raw_chunk:
                continue

            if skipped < bytes_to_skip:
                if skipped + len(raw_chunk) <= bytes_to_skip:
                    skipped += len(raw_chunk)
                    continue
                trim = bytes_to_skip - skipped
                raw_chunk = raw_chunk[trim:]
                skipped = bytes_to_skip

            remaining_in_chunk = expected_chunk_len - existing_size
            if remaining_in_chunk <= 0:
                break

            if len(raw_chunk) > remaining_in_chunk:
                raw_chunk = raw_chunk[:remaining_in_chunk]

            f.write(raw_chunk)
            chunk_len = len(raw_chunk)
            bar.update(chunk_len)
            existing_size += chunk_len

            # Reconnect if throughput stays below 40 KB/s across three consecutive 3s windows.
            now = time.time()
            if now - last_check_time >= 3.0:
                elapsed = now - last_check_time
                speed_bps = (existing_size - last_check_bytes) / elapsed
                if speed_bps < 40 * 1024:
                    stall_counter += 1
                    if stall_counter >= 3:
                        print(f"\n[!] Speed dropped too low on chunk #{chunk_index}. Reconnecting...")
                        write_temp_log(log_path, f"Speed dropped below threshold on chunk #{chunk_index}; reconnecting.")
                        raise ConnectionError("Speed dropped too low.")
                else:
                    stall_counter = 0
                last_check_time = now
                last_check_bytes = existing_size

            if existing_size >= expected_chunk_len:
                break
        else:
            reached_end_of_stream = True

    actual_chunk_size = os.path.getsize(chunk_path)
    is_last_chunk = (
        (known_total_size is not None and known_total_size > 0 and (start_byte + actual_chunk_size) >= known_total_size)
        or (reached_end_of_stream and (known_total_size is None or known_total_size == 0))
    )

    if known_total_size and known_total_size > 0:
        required_size = expected_chunk_len
    elif is_last_chunk:
        required_size = actual_chunk_size
    else:
        required_size = chunk_target_bytes

    if actual_chunk_size < required_size:
        raise IOError(f"Chunk #{chunk_index} incomplete ({actual_chunk_size}/{required_size} bytes).")

    if not verify_file_integrity(chunk_path, expected_size=required_size, log_path=log_path):
        try:
            os.remove(chunk_path)
            msg = f"Removed corrupted chunk #{chunk_index} file so only this chunk is retried."
            print(f"[*] {msg}")
            write_temp_log(log_path, msg)
        except Exception:
            pass
        raise IOError(f"Chunk #{chunk_index} failed integrity verification.")

    return True, known_total_size, is_last_chunk


def download_stream_resumable(stream_url, dest_path, max_retries=3, log_path=None, config_data=None, movie_label=None):
    """Download a stream in verified chunks and stitch them into dest_path."""
    movie_dir = os.path.dirname(dest_path)
    os.makedirs(movie_dir, exist_ok=True)
    if not log_path:
        log_path = os.path.join(movie_dir, TEMP_LOG_FILENAME)

    write_temp_log(log_path, f"Starting/resuming download for '{os.path.basename(dest_path)}' from {stream_url}")

    if stream_url and "127.0.0.1:11470" in stream_url and "download=1" not in stream_url:
        stream_url += ("&" if "?" in stream_url else "?") + "download=1"

    known_total_size = None
    try:
        head_resp = requests.head(stream_url, headers=HEADERS, timeout=10, allow_redirects=True)
        cl = head_resp.headers.get("content-length")
        if cl and cl.isdigit() and int(cl) > 0:
            known_total_size = int(cl)
            write_temp_log(log_path, f"Detected remote size via HEAD: {known_total_size} bytes.")
    except Exception:
        pass

    chunk_paths = []
    chunk_index = 0
    cursor_byte = 0

    while True:
        if known_total_size and known_total_size > 0 and cursor_byte >= known_total_size:
            break

        chunk_size = compute_chunk_size(known_total_size)
        chunk_path = get_chunk_part_path(dest_path, chunk_index)

        chunk_done = False
        is_final_chunk = False

        for attempt in range(1, max_retries + 1):
            try:
                ok, updated_total, is_last = _download_single_chunk(
                    stream_url=stream_url,
                    chunk_path=chunk_path,
                    chunk_index=chunk_index,
                    start_byte=cursor_byte,
                    chunk_target_bytes=chunk_size,
                    known_total_size=known_total_size,
                    log_path=log_path,
                )
                if updated_total and updated_total > 0:
                    known_total_size = updated_total
                if ok:
                    chunk_done = True
                    is_final_chunk = is_last
                    break
            except Exception as e:
                msg = f"Chunk #{chunk_index} attempt {attempt}/{max_retries} interrupted: {e}"
                print(f"[-] {msg}")
                write_temp_log(log_path, msg)
                if attempt < max_retries:
                    time.sleep(3)

        if not chunk_done:
            msg = f"Failed to download and verify chunk #{chunk_index} after {max_retries} attempts."
            print(f"[-] {msg}")
            print(f"[*] Preserving {len(chunk_paths)} completed chunk(s) and current progress for future resume.")
            write_temp_log(log_path, msg)
            if config_data is not None and movie_label:
                update_movie_status(
                    config_data,
                    movie_label,
                    f"Incomplete - Chunk #{chunk_index} failed ({len(chunk_paths)} chunk(s) ready)",
                )
            return False

        actual_len = os.path.getsize(chunk_path)
        chunk_paths.append(chunk_path)
        cursor_byte += actual_len
        chunk_index += 1

        if config_data is not None and movie_label:
            update_movie_status(config_data, movie_label, f"In Progress - {len(chunk_paths)} chunk(s) verified")

        if is_final_chunk:
            break
        if known_total_size and known_total_size > 0 and cursor_byte >= known_total_size:
            break

    if not chunk_paths:
        print("[-] No chunk files were downloaded.")
        write_temp_log(log_path, "No chunk files were downloaded.")
        return False

    stitched = stitch_chunk_files(chunk_paths, dest_path, expected_total_size=known_total_size, log_path=log_path)
    if stitched:
        remove_temp_log(log_path)
        if config_data is not None and movie_label:
            update_movie_status(config_data, movie_label, "Completed")
    elif config_data is not None and movie_label:
        update_movie_status(config_data, movie_label, "Stitch Failed - Chunks Preserved")

    return stitched


# ---------------------------------------------------------------------------
# Stream Selection & CLI Entrypoint
# ---------------------------------------------------------------------------

def parse_stream_info(stream):
    """Extract quality, size, and peer count labels from a stream object."""
    title_line = stream.get("title", "")
    name_line = stream.get("name", "")
    combined = f"{name_line} {title_line}"

    quality = "Unknown"
    q_match = re.search(r"\b(4k|2160p|1080p|720p|480p|HDR|DV)\b", combined, re.IGNORECASE)
    if q_match:
        quality = q_match.group(0).upper()

    size_str = "N/A"
    size_match = re.search(r"(\d+(?:\.\d+)?)\s*(GB|MB)", combined, re.IGNORECASE)
    if size_match:
        size_str = f"{size_match.group(1)} {size_match.group(2).upper()}"

    peers_str = "N/A"
    peer_match = re.search(r"(?:👤|seeders?|peers?)\s*[:]?\s*(\d+)", combined, re.IGNORECASE)
    if peer_match:
        peers_str = peer_match.group(1)

    return quality, size_str, peers_str


def process_movie(movie_meta, movie_dir, folder_name, log_path, config_data):
    """Prompt the user to pick a stream, scan existing chunks, and download/stitch."""
    title = movie_meta.get("name", "Unknown")
    year = movie_meta.get("year", "")

    streams = get_movie_streams(movie_meta.get("id"))
    if not streams:
        print("[-] No streams found for this movie.")
        write_temp_log(log_path, "No streams found for movie.")
        return False

    print("\n==================================================")
    print(f" Available Streams for: {title} ({year})")
    print("==================================================")
    for idx, stm in enumerate(streams, 1):
        q, sz, pr = parse_stream_info(stm)
        source_name = stm.get("name", "Torrentio")
        print(f"  {idx}. [{source_name}] Quality: {q} | Size: {sz} | Peers: {pr}")
    print("  0. Skip this movie")

    choice = input(f"Select source to download (0-{len(streams)}): ").strip()
    try:
        c_idx = int(choice)
        if c_idx == 0:
            print("[*] Skipping movie download.")
            write_temp_log(log_path, "User skipped movie download.")
            return False
        if c_idx < 1 or c_idx > len(streams):
            print("[-] Invalid selection. Skipping movie.")
            return False
        selected_stream = streams[c_idx - 1]
    except Exception:
        print("[-] Invalid input. Skipping movie.")
        return False

    # Scan the movie folder right after selecting a source so existing chunks can resume or stitch.
    found_parts = scan_movie_folder_for_parts(movie_dir)
    if found_parts:
        print(f"\n[+] Found {len(found_parts)} existing part file(s) in '{movie_dir}':")
        for p_idx, _, p_path in found_parts:
            p_sz = os.path.getsize(p_path) / (1024 ** 2)
            print(f"  - Chunk #{p_idx:03d}: {os.path.basename(p_path)} ({p_sz:.2f} MB)")
        write_temp_log(log_path, f"Post-selection scan found {len(found_parts)} part file(s) in {movie_dir}.")
    else:
        print(f"\n[*] No existing part files found in '{movie_dir}'. Starting fresh chunked download...")
        write_temp_log(log_path, f"Post-selection scan found no existing part files in {movie_dir}.")

    stream_url = selected_stream.get("url")
    if not stream_url:
        info_hash = selected_stream.get("infoHash")
        file_idx = selected_stream.get("fileIdx", 0)
        if info_hash:
            stream_url = f"{STREMIO_LOCAL_SERVER}/{info_hash}/{file_idx}"
        else:
            print("[-] Invalid stream parameters returned from Torrentio.")
            return False

    ext = ".mp4"
    title_lower = selected_stream.get("title", "").lower()
    if found_parts:
        _, existing_ext = os.path.splitext(found_parts[0][1])
        if existing_ext in (".mp4", ".mkv", ".avi", ".mov", ".webm"):
            ext = existing_ext
    elif ".mkv" in title_lower:
        ext = ".mkv"
    elif ".avi" in title_lower:
        ext = ".avi"

    filepath = os.path.join(movie_dir, f"{folder_name}{ext}")
    update_movie_status(config_data, folder_name, "Downloading / Processing")

    return download_stream_resumable(
        stream_url,
        filepath,
        log_path=log_path,
        config_data=config_data,
        movie_label=folder_name,
    )


def main():
    """Run the interactive movie search, chunked download, and Plex refresh workflow."""
    print("==================================================")
    print("     Plex + Stremio Automated Movie Downloader    ")
    print("==================================================")

    if not check_stremio_connection():
        print("[!] WARNING: Stremio background engine (127.0.0.1:11470) is NOT running!")
        print("    Please open Stremio or start stremio-server before downloading P2P torrents.")
        input("    Press Enter once Stremio is open to continue...")

    config = load_config()
    display_tracked_movies(config)

    plex_url = input(f"\nEnter Plex Server URL [{config.get('plex_url', 'http://127.0.0.1:32400')}]: ").strip()
    if not plex_url:
        plex_url = config.get("plex_url", "http://127.0.0.1:32400")

    plex_token = input(f"Enter your Plex Token / Server Key [{'****' if config.get('plex_token') else 'None'}]: ").strip()
    if not plex_token:
        plex_token = config.get("plex_token", "")

    config["plex_url"] = plex_url
    config["plex_token"] = plex_token
    save_config(config)

    if plex_url and plex_token:
        print("\n[*] Triggering initial Plex library refresh...")
        trigger_plex_refresh(plex_url, plex_token)

    detected_folders = get_plex_library_folders(plex_url, plex_token)
    library_root = config.get("library_root", "")

    if detected_folders:
        print("\n[+] Detected Plex movie library folder(s):")
        for idx, path in enumerate(detected_folders, 1):
            print(f"  {idx}. {path}")
        use_detected = input("Would you like to use one of the detected Plex library folders? (y/n): ").strip().lower()
        if use_detected == "y":
            if len(detected_folders) == 1:
                library_root = detected_folders[0]
            else:
                choice = input(f"Select folder number (1-{len(detected_folders)}): ").strip()
                try:
                    library_root = detected_folders[int(choice) - 1]
                except Exception:
                    library_root = detected_folders[0]

    if not library_root:
        library_root = input(
            f"Enter Plex main movie library destination folder path [{config.get('library_root', '')}]: "
        ).strip()
        if not library_root:
            library_root = config.get("library_root", "")

    if not library_root:
        print("[-] Error: Destination library folder path is required.")
        sys.exit(1)

    config["library_root"] = library_root
    save_config(config)

    clean_orphan_part_files(library_root)

    movie_query = input("\nEnter Movie name to download: ").strip()
    if not movie_query:
        print("[-] Error: Movie name is mandatory.")
        sys.exit(1)

    print(f"\n[*] Searching for movie: '{movie_query}'...")
    try:
        movie = search_movie(movie_query)
    except Exception as e:
        print(f"[-] Error connecting to Cinemeta: {e}")
        sys.exit(1)

    if not movie:
        print("[-] Error: Movie not found.")
        sys.exit(1)

    imdb_id = movie.get("id")
    movie_title = movie.get("name", "Unknown")
    movie_year = movie.get("year", "")
    print(f"[+] Found Match: {movie_title} ({movie_year}) [IMDb ID: {imdb_id}]")

    clean_title = re.sub(r'[\\/*?:"<>|]', "", movie_title)
    folder_name = f"{clean_title} ({movie_year})" if movie_year else clean_title
    movie_dir = os.path.join(library_root, folder_name)
    os.makedirs(movie_dir, exist_ok=True)
    log_path = os.path.join(movie_dir, TEMP_LOG_FILENAME)
    write_temp_log(log_path, f"Session started for '{folder_name}' (IMDb: {imdb_id}).")

    pre_parts = scan_movie_folder_for_parts(movie_dir)
    if pre_parts:
        print(f"[+] Detected {len(pre_parts)} existing part file(s) in '{movie_dir}'.")
        update_movie_status(config, folder_name, f"Part Files Detected ({len(pre_parts)} chunk(s))")
    elif not config.get("movies", {}).get(folder_name, {}).get("status"):
        update_movie_status(config, folder_name, "Pending / Not Started")

    all_watched = get_stremio_watched_movies().union(get_plex_watched_movies(plex_url, plex_token))
    if imdb_id in all_watched:
        print(f"[!] Notice: '{movie_title}' is already marked as watched in your watch history.")
        proceed = input("Do you still want to download it? (y/n): ").strip().lower()
        if proceed != "y":
            sys.exit(0)

    success = process_movie(movie, movie_dir, folder_name, log_path, config)
    if success:
        print("[*] Triggering Plex library refresh after successful movie download...")
        trigger_plex_refresh(plex_url, plex_token)

    print("\n[✓] Movie download, folder organization, and Plex refresh complete!")


if __name__ == "__main__":
    main()