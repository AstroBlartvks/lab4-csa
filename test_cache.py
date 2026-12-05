"""Тесты кеша: все 6 сценариев из задания.

Адресация байтовая: адреса кратны 4, слово n лежит по байтовому адресу n*4.
Память заполнена так, что слово по адресу a содержит значение a >> 2.
"""

import pytest

import cache as cache_mod
from cache import Cache, CacheStats, MainMemory


def _run(cache: Cache) -> None:
    """Прокрутить tick() до завершения запроса."""
    while cache.is_busy():
        cache.tick()


def make_cache() -> tuple[Cache, MainMemory]:
    """Свежий кеш с памятью 256 слов; слово по адресу a*4 содержит a."""
    ram = MainMemory(size=256)
    for i in range(256):
        ram.write(i * 4, i)
    return Cache(ram), ram


def test_cold_read_miss_then_hit() -> None:
    cache, _ = make_cache()

    cache.request(0, "read")
    _run(cache)
    assert cache.response() == 0
    assert cache.stats == CacheStats(hits=0, misses=1, writebacks=0)

    cache.request(0, "read")
    _run(cache)
    assert cache.response() == 0
    assert cache.stats == CacheStats(hits=1, misses=1, writebacks=0)


def test_line_fill_first_miss_rest_hits() -> None:
    cache, _ = make_cache()

    cache.request(0, "read")
    _run(cache)
    assert cache.response() == 0
    assert cache.stats.misses == 1

    # Остальные 3 слова той же строки (байтовые адреса 4, 8, 12) - HIT.
    for word_idx in (1, 2, 3):
        cache.request(word_idx * 4, "read")
        _run(cache)
        assert cache.response() == word_idx

    assert cache.stats == CacheStats(hits=3, misses=1, writebacks=0)


def test_eviction_clean_no_writeback() -> None:
    cache, _ = make_cache()

    cache.request(0, "read")
    _run(cache)
    assert cache.stats.misses == 1

    # Адрес 256 (слово 64) попадает в ту же строку, что и 0 - вытеснение.
    cache.request(256, "read")
    _run(cache)
    assert cache.response() == 64
    assert cache.stats == CacheStats(hits=0, misses=2, writebacks=0)


def test_eviction_dirty_writeback() -> None:
    cache, ram = make_cache()

    cache.request(0, "write", data=42)
    _run(cache)
    assert cache.stats == CacheStats(hits=0, misses=1, writebacks=0)

    cache.request(256, "read")
    _run(cache)
    assert cache.response() == 64
    assert cache.stats == CacheStats(hits=0, misses=2, writebacks=1)

    assert ram.read(0) == 42


def test_write_allocate_on_miss() -> None:
    cache, ram = make_cache()

    # Запись по байту 16 (слово 4, строка index=1) - write-allocate (MISS).
    cache.request(16, "write", data=77)
    _run(cache)
    assert cache.stats == CacheStats(hits=0, misses=1, writebacks=0)

    # Байт 20 (слово 5) - та же строка -> HIT, значение слова 5.
    cache.request(20, "read")
    _run(cache)
    assert cache.response() == 5
    assert cache.stats == CacheStats(hits=1, misses=1, writebacks=0)

    # Байт 272 (слово 68, та же строка index=1, другой tag) - вытеснение грязной.
    cache.request(272, "read")
    _run(cache)
    assert ram.read(16) == 77
    assert cache.stats == CacheStats(hits=1, misses=2, writebacks=1)


def test_write_hit_after_write_allocate() -> None:
    cache, _ = make_cache()

    cache.request(0, "write", data=10)
    _run(cache)
    assert cache.stats == CacheStats(hits=0, misses=1, writebacks=0)

    cache.request(0, "write", data=20)
    _run(cache)
    assert cache.stats == CacheStats(hits=1, misses=1, writebacks=0)

    cache.request(0, "read")
    _run(cache)
    assert cache.response() == 20
    assert cache.stats == CacheStats(hits=2, misses=1, writebacks=0)


def test_mmio_bypass(monkeypatch: pytest.MonkeyPatch) -> None:
    mmio_addr = 200
    monkeypatch.setattr(cache_mod, "MMIO_BASE", mmio_addr)

    ram = MainMemory(size=256)
    ram.write(mmio_addr, 255)
    c = Cache(ram)
    c.request(mmio_addr, "read")
    _run(c)
    assert c.response() == 255
    assert c.stats == CacheStats(hits=0, misses=0, writebacks=0)


def test_timing_miss_ticks() -> None:
    cache, _ = make_cache()

    cache.request(0, "read")
    ticks = 0
    while cache.is_busy():
        cache.tick()
        ticks += 1
    assert ticks == 10  # 9 stall + 1 execute


def test_timing_dirty_eviction_ticks() -> None:
    cache, _ = make_cache()

    cache.request(0, "write", data=1)
    _run(cache)

    cache.request(256, "read")
    ticks = 0
    while cache.is_busy():
        cache.tick()
        ticks += 1
    assert ticks == 19  # 18 stall + 1 execute


def test_timing_hit_ticks() -> None:
    cache, _ = make_cache()

    cache.request(0, "read")
    _run(cache)

    cache.request(0, "read")
    assert not cache.is_busy()
    ticks = 0
    while cache.is_busy():
        cache.tick()
        ticks += 1
    assert ticks == 0


@pytest.mark.parametrize(
    ("byte_addr", "expected"),
    [
        (0x0000, (0, 0, 0)),
        (0x0004, (0, 0, 1)),
        (0x003C, (0, 3, 3)),
        (0x0040, (0, 4, 0)),
        (0x00FC, (0, 15, 3)),
        (0x0100, (1, 0, 0)),
        (0x010C, (1, 0, 3)),
        (0x3FFFC, (1023, 15, 3)),
    ],
)
def test_split_roundtrip(byte_addr: int, expected: tuple[int, int, int]) -> None:
    tag, index, offset = cache_mod._split(byte_addr)
    assert (tag, index, offset) == expected
    assert cache_mod._line_byte_base(tag, index) + offset * 4 == byte_addr
