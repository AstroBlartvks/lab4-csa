"""Three-level, single-request memory management unit."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from enum import Enum, IntEnum, auto

from cache import MMIO_BASE, MMIO_IN_PORT, MMIO_IN_STATUS, MMIO_OUT_PORT, Cache
from microcode import MemOp

log = logging.getLogger(__name__)

PAGE_SHIFT = 7
PAGE_SIZE = 1 << PAGE_SHIFT
_TLB_SIZE = 8

PTE_VALID = 0x01
PTE_LEAF = 0x02
PTE_R = 0x04
PTE_W = 0x08
PTE_X = 0x10
PTE_U = 0x20
_PTE_FLAGS = 0x3F
_INDEX_BITS = (7, 7, 6)  # indexed by LEVEL: L3=0, L2=1, L1=2
ROOT_TABLE_BYTES = (1 << _INDEX_BITS[2]) * 4
_ACCESS_RIGHT = {MemOp.Read: PTE_R, MemOp.Write: PTE_W, MemOp.Fetch: PTE_X}
_USER_MMIO = {MMIO_IN_PORT: MemOp.Read, MMIO_IN_STATUS: MemOp.Read, MMIO_OUT_PORT: MemOp.Write}


class Mode(IntEnum):
    M = 0
    U = 1


class FaultCause(IntEnum):
    NOT_PRESENT = 1
    PERMISSION = 2
    INVALID_ADDRESS = 3
    INVALID_PTE = 4
    PRIVILEGED = 5
    ILLEGAL_INSTRUCTION = 6


class _WalkState(Enum):
    IDLE = auto()
    WALK_INIT = auto()
    PTE_REQ = auto()
    PTE_WAIT = auto()
    CHECK = auto()
    DONE = auto()
    FAULT = auto()


@dataclass(frozen=True)
class PageFault:
    va: int
    access: MemOp
    cause: FaultCause


@dataclass(frozen=True, slots=True)
class _TlbEntry:
    vpn: int
    base: int
    flags: int


class MemoryManagementUnit:
    """Translate addresses via an eight-entry TLB or the physical page tables."""

    def __init__(self, cache: Cache) -> None:
        self._cache = cache
        self._ptbr = 0
        self._tlb: list[_TlbEntry | None] = [None] * _TLB_SIZE
        self._tlb_next = 0
        self.tlb_hits = 0
        self.tlb_misses = 0
        self._route = "bypass"
        self._state = _WalkState.IDLE
        self._va = 0
        self._access = MemOp.Read
        self._level = 2
        self._base = 0
        self._pte_addr = 0
        self._pte_reg = 0
        self._result: int | PageFault | None = None

    @property
    def ptbr(self) -> int:
        return self._ptbr

    @ptbr.setter
    def ptbr(self, value: int) -> None:
        if value != self._ptbr:
            self._ptbr = value
            self.flush_tlb()

    def flush_tlb(self) -> None:
        self._tlb = [None] * _TLB_SIZE
        self._tlb_next = 0
        log.debug("TLB flush")

    def log_tlb_stats(self) -> None:
        if self.tlb_hits or self.tlb_misses:
            log.debug("TLB hits=%d misses=%d", self.tlb_hits, self.tlb_misses)

    def begin(self, va: int, access: MemOp) -> None:
        assert not self.is_busy()
        self._va = va
        self._access = access
        self._route = "bypass"
        self._state = _WalkState.WALK_INIT

    def is_busy(self) -> bool:
        return self._state != _WalkState.IDLE

    def tick(self) -> int | PageFault | None:
        """Advance the walk and hand PA or PageFault to the CU once."""
        state = self._state
        assert state != _WalkState.IDLE
        if state == _WalkState.WALK_INIT:
            self._start_walk()
        elif state in (_WalkState.PTE_REQ, _WalkState.PTE_WAIT):
            self._tick_pte_port()
        elif state == _WalkState.CHECK:
            self._decode()
        else:
            result = self._result
            assert result is not None
            self._result = None
            self._state = _WalkState.IDLE
            return result
        return None

    def _start_walk(self) -> None:
        if self._va >= MMIO_BASE:
            if _USER_MMIO.get(self._va) == self._access:
                self._done(self._va)
            else:
                self._fault(FaultCause.PERMISSION)
            return
        if self._va < 0 or self._va & 3 or self._va >= 1 << (PAGE_SHIFT + sum(_INDEX_BITS)):
            self._fault(FaultCause.INVALID_ADDRESS)
            return
        if self._lookup_tlb():
            return
        self._base = self.ptbr
        self._level = 2
        self._select_pte()

    def _lookup_tlb(self) -> bool:
        vpn = self._va >> PAGE_SHIFT
        for entry in self._tlb:
            if entry is not None and entry.vpn == vpn:
                self.tlb_hits += 1
                self._route = "TLB hit"
                if self._permits(entry.flags):
                    self._done(entry.base + (self._va & (PAGE_SIZE - 1)))
                else:
                    self._fault(FaultCause.PERMISSION)
                return True
        self.tlb_misses += 1
        self._route = "TLB miss"
        return False

    def _permits(self, flags: int) -> bool:
        required = PTE_U | _ACCESS_RIGHT[self._access]
        return flags & required == required

    def _select_pte(self) -> None:
        count = 1 << _INDEX_BITS[self._level]
        if self._base % PAGE_SIZE or self._base < 0 or self._base + count * 4 > self._cache.memory_size:
            self._fault(FaultCause.INVALID_PTE)
            return
        index = (self._va >> (PAGE_SHIFT + 7 * self._level)) & (count - 1)
        self._pte_addr = self._base + 4 * index
        self._state = _WalkState.PTE_REQ

    def _tick_pte_port(self) -> None:
        if self._state == _WalkState.PTE_REQ:
            self._cache.request(self._pte_addr, "read")
            self._state = _WalkState.PTE_WAIT
        elif self._cache.is_busy():
            self._cache.tick()
        else:
            self._pte_reg = self._cache.response() & 0xFFFFFFFF
            self._state = _WalkState.CHECK

    def _decode(self) -> None:
        flags = self._pte_reg & 0xFFFF
        base = (self._pte_reg >> 16) << PAGE_SHIFT
        if not flags & PTE_VALID:
            self._fault(FaultCause.NOT_PRESENT)
        elif flags & ~_PTE_FLAGS:
            self._fault(FaultCause.INVALID_PTE)
        elif flags & PTE_LEAF:
            self._leaf(base, flags)
        elif flags != PTE_VALID or self._level == 0:
            self._fault(FaultCause.INVALID_PTE)
        else:
            self._base = base
            self._level -= 1
            self._select_pte()

    def _leaf(self, base: int, flags: int) -> None:
        size = 1 << (PAGE_SHIFT + 7 * self._level)
        if base % size or base + size > self._cache.memory_size:
            self._fault(FaultCause.INVALID_PTE)
        elif not self._permits(flags):
            self._fault(FaultCause.PERMISSION)
        else:
            if self._level == 0:
                self._tlb[self._tlb_next] = _TlbEntry(self._va >> PAGE_SHIFT, base, flags)
                self._tlb_next = (self._tlb_next + 1) % _TLB_SIZE
            self._done(base + (self._va & (size - 1)))

    def _done(self, pa: int) -> None:
        log.debug("MMU %s VA=%08X -> PA=%08X (%s)", self._access.value, self._va, pa, self._route)
        self._result = pa
        self._state = _WalkState.DONE

    def _fault(self, cause: FaultCause) -> None:
        log.debug("MMU %s VA=%08X -> %s (%s)", self._access.value, self._va, cause.name, self._route)
        self._result = PageFault(self._va, self._access, cause)
        self._state = _WalkState.FAULT
