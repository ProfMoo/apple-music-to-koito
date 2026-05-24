from __future__ import annotations

import argparse
import hashlib
import json
import struct
import subprocess
import sys
import zlib
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path


DECRYPTION_KEY = "BHUILuilfghuila3"
MAC_EPOCH = datetime(1904, 1, 1, tzinfo=UTC)
MAX_SYNTHETIC_PLAY_DATE = datetime(2019, 12, 31, 23, 59, 59, tzinfo=UTC)
FALLBACK_LAST_PLAY_DATE = datetime(2016, 7, 9, 23, 59, 59, tzinfo=UTC)

TRACK_TEXT_SUBTYPES = {
    0x0002: "name",
    0x0003: "album",
    0x0004: "artist",
    0x001B: "album_artist",
}


@dataclass
class Track:
    persistent_id: str
    name: str = ""
    album: str = ""
    artist: str = ""
    album_artist: str = ""
    total_time: int = 0
    date_added: datetime | None = None
    play_date: datetime | None = None
    play_count: int = 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Convert Apple Music .musiclibrary data into Koito-importable JSON."
    )
    parser.add_argument(
        "library",
        nargs="?",
        default="input/Music Library.musiclibrary",
        help="Path to .musiclibrary package or Library.musicdb file (default: ./input/Music Library.musiclibrary)",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("output"),
        help="Output directory for JSON files (default: ./output)",
    )
    args = parser.parse_args()

    library_path = Path(args.library)
    musicdb_path = resolve_musicdb_path(library_path)

    tracks = load_tracks(musicdb_path)
    records_by_year, stats = build_records(tracks)
    if not records_by_year:
        print("No playable listens found.", file=sys.stderr)
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    for old_file in args.out.glob("Streaming_History_Audio_*_0.json"):
        old_file.unlink()

    written = []
    for year, records in sorted(records_by_year.items()):
        records.sort(key=lambda row: str(row["ts"]))
        out_path = args.out / f"Streaming_History_Audio_{year}_0.json"
        out_path.write_text(json.dumps(records, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        written.append((out_path, len(records)))

    total_hours = sum(record["ms_played"] for records in records_by_year.values() for record in records) / 3_600_000
    print(f"Read {stats['tracks_seen']:,} tracks from {musicdb_path.name}")
    print(f"Expanded {stats['tracks_emitted']:,} played tracks into {stats['listens_emitted']:,} synthetic listens")
    print(f"Skipped without play date: {stats['missing_play_date']:,}")
    print(f"Skipped without title/artist: {stats['missing_metadata']:,}")
    print(f"Total ms_played: {total_hours:.1f} hours")
    print(f"Wrote {len(written)} file(s) to {args.out}/:")
    for path, count in written:
        print(f"  {path.name}: {count:,} records")

    return 0


def resolve_musicdb_path(path: Path) -> Path:
    if path.is_dir():
        musicdb_path = path / "Library.musicdb"
    elif path.name == "Library.musicdb":
        musicdb_path = path
    else:
        raise SystemExit(f"Unsupported input path: {path}")

    if not musicdb_path.exists():
        raise SystemExit(f"Library.musicdb not found: {musicdb_path}")

    return musicdb_path


def load_tracks(musicdb_path: Path) -> list[Track]:
    raw_bytes = get_library_bytes(musicdb_path)
    stream = BytesIO(raw_bytes)
    tracks: list[Track] = []

    while True:
        chunk = read_next_chunk(stream)
        if chunk is None:
            break
        chunk_type, chunk_bytes = chunk
        if chunk_type != b"itma":
            continue
        tracks.append(parse_track(chunk_bytes, stream))

    return tracks


def get_library_bytes(musicdb_path: Path) -> bytes:
    file_bytes = musicdb_path.read_bytes()
    if file_bytes[:4] != b"hfma":
        raise SystemExit(f"Unsupported file signature in {musicdb_path}")

    header_size = unpack_u32(file_bytes, 4)
    file_size = unpack_u32(file_bytes, 8)
    if len(file_bytes) != file_size:
        raise SystemExit("musicdb file size metadata mismatch")

    encrypted_size = unpack_u32(file_bytes, 84)
    data_size = file_size - header_size
    if encrypted_size > file_size:
        encrypted_size = data_size - (data_size % 16)

    encrypted = file_bytes[header_size:header_size + encrypted_size]
    remainder = file_bytes[header_size + encrypted_size:]
    decrypted = decrypt_aes_ecb(encrypted) if encrypted else b""

    try:
        payload = zlib.decompress(decrypted + remainder)
    except zlib.error as exc:
        raise SystemExit(f"Failed to decompress decrypted Library.musicdb payload: {exc}") from exc

    return file_bytes[:header_size] + payload


def decrypt_aes_ecb(ciphertext: bytes) -> bytes:
    key_hex = DECRYPTION_KEY.encode("ascii").hex()
    proc = subprocess.run(
        [
            "openssl",
            "enc",
            "-aes-128-ecb",
            "-d",
            "-nopad",
            "-nosalt",
            "-K",
            key_hex,
        ],
        input=ciphertext,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise SystemExit(f"openssl AES decrypt failed: {stderr or 'unknown error'}")
    return proc.stdout


def read_next_chunk(stream: BytesIO) -> tuple[bytes, bytes] | None:
    initial = stream.read(12)
    if initial == b"":
        return None
    if len(initial) < 12:
        raise SystemExit("Unexpected EOF while reading musicdb chunk header")

    chunk_type = initial[:4]
    length_offset = 8 if chunk_type == b"boma" else 4
    chunk_length = struct.unpack_from("<I", initial, length_offset)[0]
    if chunk_length < len(initial):
        raise SystemExit(f"Invalid chunk length for {chunk_type!r}: {chunk_length}")

    rest = stream.read(chunk_length - len(initial))
    if len(rest) != chunk_length - len(initial):
        raise SystemExit(f"Unexpected EOF while reading {chunk_type!r} chunk")
    return chunk_type, initial + rest


def parse_track(itma_bytes: bytes, stream: BytesIO) -> Track:
    if itma_bytes[:4] != b"itma":
        raise SystemExit("Expected itma chunk")

    track = Track(
        persistent_id=bytes_to_id(itma_bytes[16:24]),
    )
    boma_sections = unpack_u32(itma_bytes, 12)

    for _ in range(boma_sections):
        chunk = read_next_chunk(stream)
        if chunk is None:
            raise SystemExit("Unexpected EOF while reading track boma chunks")
        chunk_type, boma_bytes = chunk
        if chunk_type != b"boma":
            raise SystemExit(f"Expected boma after itma, got {chunk_type!r}")
        parse_track_boma(track, boma_bytes)

    return track


def parse_track_boma(track: Track, boma_bytes: bytes) -> None:
    subtype = unpack_u32(boma_bytes, 12)

    if subtype in TRACK_TEXT_SUBTYPES:
        text = parse_utf_boma(boma_bytes).strip()
        setattr(track, TRACK_TEXT_SUBTYPES[subtype], text)
        return

    if subtype == 0x0001:
        track.date_added = macos_timestamp_or_none(unpack_u32(boma_bytes, 112))
        track.total_time = unpack_u32(boma_bytes, 176)
        return

    if subtype == 0x0017:
        track.play_date = macos_timestamp_or_none(unpack_u32(boma_bytes, 28))
        play_count_1 = unpack_u32(boma_bytes, 32)
        play_count_2 = unpack_u32(boma_bytes, 36)
        track.play_count = max(play_count_1, play_count_2)


def parse_utf_boma(boma_bytes: bytes) -> str:
    encoding_flag = unpack_u32(boma_bytes, 20)
    if encoding_flag not in {1, 2}:
        raise SystemExit(f"Unexpected boma text encoding flag: {encoding_flag}")
    text_len = unpack_u32(boma_bytes, 24)
    encoding = "utf-16" if encoding_flag == 1 else "utf-8"
    text_bytes = boma_bytes[36:36 + text_len]
    return text_bytes.decode(encoding)


def build_records(tracks: list[Track]) -> tuple[dict[int, list[dict[str, object]]], dict[str, int]]:
    records_by_year: dict[int, list[dict[str, object]]] = defaultdict(list)
    stats = {
        "tracks_seen": len(tracks),
        "tracks_emitted": 0,
        "listens_emitted": 0,
        "missing_play_date": 0,
        "missing_metadata": 0,
    }

    for track in tracks:
        if track.play_count <= 0:
            continue

        if not track.play_date:
            stats["missing_play_date"] += 1
            continue

        title = track.name.strip()
        artist = (track.album_artist or track.artist).strip()
        album = track.album.strip()
        if not title or not artist:
            stats["missing_metadata"] += 1
            continue

        timestamps = synthetic_timestamps(track)
        for played_at in timestamps:
            record = {
                "ts": played_at.isoformat().replace("+00:00", "Z"),
                "platform": "Apple Music (synthetic from library stats)",
                "ms_played": track.total_time,
                "conn_country": "",
                "ip_addr": "",
                "master_metadata_track_name": title,
                "master_metadata_album_artist_name": artist,
                "master_metadata_album_album_name": album,
                "spotify_track_uri": None,
                "episode_name": None,
                "episode_show_name": None,
                "spotify_episode_uri": None,
                "audiobook_title": None,
                "audiobook_uri": None,
                "audiobook_chapter_uri": None,
                "audiobook_chapter_title": None,
                "reason_start": "trackdone",
                "reason_end": "trackdone",
                "shuffle": False,
                "skipped": False,
                "offline": False,
                "offline_timestamp": None,
                "incognito_mode": False,
            }
            records_by_year[played_at.year].append(record)

        stats["tracks_emitted"] += 1
        stats["listens_emitted"] += len(timestamps)

    return records_by_year, stats


def synthetic_timestamps(track: Track) -> list[datetime]:
    end = effective_play_end(track.play_date)
    start = track.date_added if track.date_added and track.date_added <= end else fallback_start(end, track.play_count)

    count = max(track.play_count, 1)
    if count == 1 or start == end:
        return [end]

    total_seconds = int((end - start).total_seconds())
    if total_seconds <= 0:
        return [end for _ in range(count)]

    timestamps: list[datetime] = []
    for index in range(count):
        bucket_start = total_seconds * index // count
        bucket_end = total_seconds * (index + 1) // count
        bucket_width = max(bucket_end - bucket_start, 1)
        offset = deterministic_offset(track.persistent_id, index, bucket_width)
        second = min(bucket_start + offset, total_seconds)
        timestamps.append(start + timedelta(seconds=second))

    timestamps[-1] = end
    return timestamps


def fallback_start(end: datetime, play_count: int) -> datetime:
    # Some migrated Apple Music libraries have bogus recent added dates even when
    # last-played timestamps are old. In that case, synthesize a reasonable window
    # ending at the known last play instead of collapsing every track to one row.
    span_days = max(30, min(play_count * 2, 365 * 5))
    return end - timedelta(days=span_days)


def effective_play_end(play_date: datetime | None) -> datetime:
    if not play_date:
        return MAC_EPOCH
    if play_date <= MAX_SYNTHETIC_PLAY_DATE:
        return play_date
    return FALLBACK_LAST_PLAY_DATE


def deterministic_offset(persistent_id: str, index: int, width: int) -> int:
    digest = hashlib.sha256(f"{persistent_id}:{index}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % width


def bytes_to_id(value: bytes) -> str:
    swapped = value[::-1]
    raw = int.from_bytes(swapped, "big")
    return f"{raw:016X}"


def macos_timestamp_or_none(value: int) -> datetime | None:
    if value == 0:
        return None
    return MAC_EPOCH + timedelta(seconds=value)


def unpack_u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


if __name__ == "__main__":
    raise SystemExit(main())
