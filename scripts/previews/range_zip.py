"""Validated HTTP range reads for ZIP directories and image members."""
import atexit
import io
import re
import struct
import threading
import zipfile
import zlib
from dataclasses import dataclass

from scripts.previews import http_pool

EOCD = struct.Struct("<4s4H2LH")
LOCAL_HEADER = struct.Struct("<4s5H3L2H")
TAIL_SIZE = EOCD.size
MAX_DIRECTORY_BYTES = 64 * 1024**2
MAX_IMAGE_BYTES = 20 * 1024**2
USER_AGENT = "sif-official-previews/1"
_pool_lock = threading.Lock()
_default_pool = http_pool.HTTPPool()


def _close_default_pool() -> None:
    with _pool_lock:
        pool = _default_pool
    pool.close()


atexit.register(_close_default_pool)


def close_connections() -> None:
    """Close and replace the standalone range reader's shared pool."""
    global _default_pool
    with _pool_lock:
        previous = _default_pool
        _default_pool = http_pool.HTTPPool()
    previous.close()

@dataclass(frozen=True)
class Member:
    url: str
    member: str
    local_header_offset: int
    compressed_size: int
    uncompressed_size: int
    compress_type: int
    crc32: int

def read_range(url: str, start: int, size: int, *, pool: http_pool.HTTPPool | None = None) -> tuple[bytes, int]:
    """Read and verify a suffix or exact byte range without a full-body fallback."""
    if type(size) is not int or size <= 0:
        raise ValueError('Range size must be positive')
    value = f"bytes=-{size}" if start < 0 else f"bytes={start}-{start + size - 1}"

    def consume(response):
        match = re.fullmatch(
            r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("Content-Range", "")
        )
        encodings = response.headers.get_all("Content-Encoding")
        if (
            response.status != 206
            or match is None
            or (
                encodings is not None
                and any(
                    part.strip().lower() != "identity"
                    for header in encodings
                    for part in header.split(",")
                )
            )
        ):
            raise ValueError(f"Provider did not honor {value}")
        first, last, total = map(int, match.groups())
        expected_start = max(0, total - size) if start < 0 else start
        expected_size = min(size, total) if start < 0 else size
        if (
            first != expected_start
            or last != first + expected_size - 1
            or last >= total
        ):
            raise ValueError(f"Unexpected Content-Range for {value}: {match[0]}")
        data = response.read(expected_size + 1)
        if len(data) != expected_size:
            raise http_pool.IncompleteResponse(f"Incomplete response for {value}")
        return data, total

    if pool is None:
        with _pool_lock:
            pool = _default_pool
    return pool.request(url, headers={
        "Range": value, "Accept-Encoding": "identity", "User-Agent": USER_AGENT,
    }, timeout=20, consume=consume)


def scan_zip(url: str, *, pool: http_pool.HTTPPool | None = None) -> dict[str, Member]:
    """Read EOCD and the central directory, keeping original member offsets."""
    def fetch(start, size):
        return read_range(url, start, size) if pool is None else read_range(url, start, size, pool=pool)

    tail, total = fetch(-1, TAIL_SIZE)
    def find_end(data):
        position = len(data)
        while (position := data.rfind(b"PK\x05\x06", 0, position)) >= 0:
            if position + EOCD.size > len(data):
                continue
            _, disk, directory_disk, disk_count, count, size, offset, comment = EOCD.unpack_from(data, position)
            end = total - len(data) + position
            if (position + EOCD.size + comment == len(data) and not disk and not directory_disk
                    and disk_count == count and size <= MAX_DIRECTORY_BYTES
                    and offset + size == end and bool(size) == bool(count)):
                return count, size, offset
        return None

    entry = find_end(tail)
    if entry is None and total > len(tail):
        tail, new_total = fetch(-1, min(total, 65557))
        if new_total != total:
            raise zipfile.BadZipFile("ZIP changed during range scanning")
        entry = find_end(tail)
    if entry is None:
        raise zipfile.BadZipFile("Invalid or unsupported end of central directory")
    count, size, offset = entry
    if not count and not size:
        return {}
    directory, directory_total = fetch(offset, size)
    if directory_total != total:
        raise zipfile.BadZipFile("ZIP changed during range scanning")

    # A synthetic archive with its directory at zero lets zipfile parse names
    # and metadata while preserving the original local header offsets.
    trailer = EOCD.pack(b"PK\x05\x06", 0, 0, count, count, size, 0, 0)
    with zipfile.ZipFile(io.BytesIO(directory + trailer)) as archive:
        members = archive.infolist()
    if len(members) != count:
        raise zipfile.BadZipFile("ZIP directory member count mismatch")
    return {
        name: Member(
            url,
            entry.orig_filename,
            entry.header_offset,
            entry.compress_size,
            entry.file_size,
            entry.compress_type,
            entry.CRC,
        )
        for entry in members
        if not entry.is_dir()
        and entry.file_size > 0
        and not entry.flag_bits & 0x41
        and entry.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
        and (name := entry.orig_filename.removeprefix("external/"))
        and entry.header_offset + LOCAL_HEADER.size + entry.compress_size <= offset
    }


def extract_member(entry: Member, *, pool: http_pool.HTTPPool | None = None) -> bytes:
    """Read and verify one image member using exact ranges."""
    if not entry.member.lower().endswith((".png", ".jpg", ".jpeg", ".imag", ".texb")):
        raise ValueError("ZIP member is not a preview image")
    if max(entry.uncompressed_size, entry.compressed_size) > MAX_IMAGE_BYTES:
        raise ValueError("ZIP image exceeds the preview size limit")
    def fetch(start, size):
        return read_range(entry.url, start, size) if pool is None else read_range(entry.url, start, size, pool=pool)

    header, total = fetch(entry.local_header_offset, LOCAL_HEADER.size)
    signature, _, flags, method, _, _, _, _, _, name_size, extra_size = (
        LOCAL_HEADER.unpack(header)
    )
    if (
        signature != b"PK\x03\x04"
        or flags & 0x41
        or method != entry.compress_type
        or not name_size
    ):
        raise zipfile.BadZipFile("Invalid ZIP local header")
    block, payload_total = fetch(
        entry.local_header_offset + LOCAL_HEADER.size,
        name_size + extra_size + entry.compressed_size,
    )
    if (
        payload_total != total
        or block[:name_size].decode("utf-8" if flags & 0x800 else "cp437")
        != entry.member
    ):
        raise zipfile.BadZipFile("ZIP local header does not match the indexed member")
    payload = block[name_size + extra_size :]
    if method == zipfile.ZIP_DEFLATED:
        decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        payload = decoder.decompress(payload, entry.uncompressed_size + 1)
        if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
            raise zipfile.BadZipFile("Invalid or oversized ZIP deflate stream")
    if len(payload) != entry.uncompressed_size or zlib.crc32(payload) != entry.crc32:
        raise zipfile.BadZipFile("ZIP member size or CRC32 mismatch")
    return payload

