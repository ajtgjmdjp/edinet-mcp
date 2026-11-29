"""Tests for edinet_mcp._cache."""

from __future__ import annotations

import os
import sys
import time
from typing import TYPE_CHECKING

import pytest

from edinet_mcp._cache import DiskCache

if TYPE_CHECKING:
    from pathlib import Path

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX permission bits are not enforced on Windows"
)


class TestDiskCache:
    def test_put_and_get_json(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        cache.put_json("ns", {"k": "v"}, {"data": 42})
        result = cache.get_json("ns", {"k": "v"})
        assert result == {"data": 42}

    def test_get_json_miss(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        assert cache.get_json("ns", {"k": "missing"}) is None

    def test_put_and_get_file(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        path = cache.put_file("ns", {"k": "v"}, b"hello", suffix=".txt")
        assert path.read_bytes() == b"hello"

        result = cache.get_file("ns", {"k": "v"}, suffix=".txt")
        assert result is not None
        assert result.read_bytes() == b"hello"

    def test_get_file_miss(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        assert cache.get_file("ns", {"k": "missing"}) is None

    def test_clear(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        cache.put_json("ns", {"k": "v"}, {"data": 1})
        cache.clear()
        assert cache.get_json("ns", {"k": "v"}) is None

    @posix_only
    def test_file_permissions(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        path = cache.put_json("ns", {"k": "v"}, {"data": 1})
        mode = os.stat(path).st_mode & 0o777
        assert mode == 0o600


class TestCacheTTL:
    def test_json_within_max_age(self, tmp_path: Path) -> None:
        """Cached JSON within max_age is returned."""
        cache = DiskCache(tmp_path)
        cache.put_json("ns", {"k": "v"}, {"data": 1})
        result = cache.get_json("ns", {"k": "v"}, max_age=3600)
        assert result == {"data": 1}

    def test_json_expired(self, tmp_path: Path) -> None:
        """Expired JSON cache returns None."""
        cache = DiskCache(tmp_path)
        path = cache.put_json("ns", {"k": "v"}, {"data": 1})
        # Backdate the file modification time by 2 hours
        old_time = time.time() - 7200
        os.utime(path, (old_time, old_time))

        result = cache.get_json("ns", {"k": "v"}, max_age=3600)
        assert result is None

    def test_json_no_max_age_never_expires(self, tmp_path: Path) -> None:
        """Without max_age, cache never expires."""
        cache = DiskCache(tmp_path)
        path = cache.put_json("ns", {"k": "v"}, {"data": 1})
        old_time = time.time() - 365 * 24 * 3600  # 1 year ago
        os.utime(path, (old_time, old_time))

        result = cache.get_json("ns", {"k": "v"})
        assert result == {"data": 1}

    def test_file_within_max_age(self, tmp_path: Path) -> None:
        """Cached file within max_age is returned."""
        cache = DiskCache(tmp_path)
        cache.put_file("ns", {"k": "v"}, b"data", suffix=".bin")
        result = cache.get_file("ns", {"k": "v"}, suffix=".bin", max_age=3600)
        assert result is not None

    def test_file_expired(self, tmp_path: Path) -> None:
        """Expired file cache returns None."""
        cache = DiskCache(tmp_path)
        path = cache.put_file("ns", {"k": "v"}, b"data", suffix=".bin")
        old_time = time.time() - 7200
        os.utime(path, (old_time, old_time))

        result = cache.get_file("ns", {"k": "v"}, suffix=".bin", max_age=3600)
        assert result is None


class TestCorruptCache:
    """A corrupt JSON cache entry must behave as a miss, not crash forever."""

    def test_corrupt_json_treated_as_miss_and_removed(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        path = cache.put_json("filings", {"date": "2026-07-17"}, {"ok": True})
        path.write_text("{not valid json", encoding="utf-8")

        assert cache.get_json("filings", {"date": "2026-07-17"}) is None
        # The poisoned entry is deleted so the next fetch can repopulate it
        assert not path.exists()

    def test_valid_json_still_returned(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        cache.put_json("filings", {"date": "2026-07-17"}, {"ok": True})
        assert cache.get_json("filings", {"date": "2026-07-17"}) == {"ok": True}


class TestAtomicWrites:
    def test_no_partial_file_visible_at_final_path(self, tmp_path: Path) -> None:
        """put_json must write via a temp file + atomic replace, so the
        final path never holds partial data (no .tmp residue either)."""
        cache = DiskCache(tmp_path)
        path = cache.put_json("ns", {"k": 1}, {"a": 1})
        assert path.exists()
        leftovers = [p for p in path.parent.iterdir() if p.name != path.name]
        assert leftovers == []

    @posix_only
    def test_file_permissions_restricted(self, tmp_path: Path) -> None:
        cache = DiskCache(tmp_path)
        path = cache.put_file("docs", {"k": 1}, b"data", suffix=".zip")
        assert (path.stat().st_mode & 0o777) == 0o600

    def test_symlink_target_not_followed(self, tmp_path: Path) -> None:
        """A pre-planted symlink at the cache path must not cause writes
        through to the symlink target."""
        cache = DiskCache(tmp_path)
        victim = tmp_path / "victim.txt"
        victim.write_text("original")
        # Plant a symlink where the cache entry would go
        expected = cache.put_file("docs", {"k": 2}, b"probe", suffix=".zip")
        expected.unlink()
        expected.symlink_to(victim)
        cache.put_file("docs", {"k": 2}, b"overwritten", suffix=".zip")
        assert victim.read_text() == "original"


class TestPortableOpenFlags:
    """Windows has no os.O_NOFOLLOW and opens files in text mode by default."""

    def test_write_works_without_o_nofollow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
        cache = DiskCache(tmp_path)
        path = cache.put_file("ns", {"k": "v"}, b"data", suffix=".zip")
        assert path.read_bytes() == b"data"

    def test_bytes_round_trip_unchanged(self, tmp_path: Path) -> None:
        """LF bytes must not become CRLF (the Windows text-mode default)."""
        cache = DiskCache(tmp_path)
        payload = b"PK\x05\x06\n\r\n\x00" * 64
        path = cache.put_file("ns", {"k": "v"}, payload, suffix=".zip")
        assert path.read_bytes() == payload

    def test_binary_flag_passed_when_platform_defines_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        real_o_binary = getattr(os, "O_BINARY", None)
        o_binary = real_o_binary if real_o_binary is not None else 0x8000
        seen: list[int] = []
        real_open = os.open

        def spy_open(path: str, flags: int, mode: int = 0o777) -> int:
            seen.append(flags)
            if real_o_binary is None:
                flags &= ~o_binary  # the fake flag means nothing to this OS
            return real_open(path, flags, mode)

        monkeypatch.setattr(os, "O_BINARY", o_binary, raising=False)
        monkeypatch.setattr(os, "open", spy_open)
        cache = DiskCache(tmp_path)
        cache.put_file("ns", {"k": "v"}, b"data", suffix=".zip")
        assert seen and all(flags & o_binary for flags in seen)
