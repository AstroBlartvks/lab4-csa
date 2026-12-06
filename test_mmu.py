import logging
from pathlib import Path
from struct import iter_unpack

import pytest

from cache import MMIO_DISK_ADDR, MMIO_OUT_PORT, Cache, MainDisk, MainMemory
from isa import Instruction, Opcode, to_bytes
from machine import simulation
from microcode import MemOp
from mmu import PTE_LEAF, PTE_R, PTE_U, PTE_VALID, PTE_X, FaultCause, MemoryManagementUnit, PageFault
from translator import translate

_ROOT = 0x3000
_L2 = 0x3200
_L3 = 0x3400
_CONSOLE: list[Instruction] = [
    {"opcode": Opcode.LIT, "operand": MMIO_OUT_PORT},
    {"opcode": Opcode.STORE},
]


def _pte(pa: int, flags: int) -> int:
    return (pa >> 7) << 16 | flags


def _write(pa: int, value: int) -> str:
    return f"{value} {pa} !"


def _program(code: list[Instruction], pages: dict[int, tuple[int, int]], entry: int = 0) -> str:
    writes = [_write(_ROOT, _pte(_L2, PTE_VALID)), _write(_L2, _pte(_L3, PTE_VALID))]
    for va, (pa, flags) in pages.items():
        writes.append(_write(_L3 + va // 128 * 4, _pte(pa, flags | PTE_VALID | PTE_LEAF)))
    for offset, (word,) in enumerate(iter_unpack(">I", to_bytes(code))):
        va = entry + 4 * offset
        base, _ = pages[va & ~127]
        writes.append(_write(base + (va & 127), word))
    return " ".join(writes)


def _run_guest(source: str, disk_path: Path) -> str:
    code = translate(source, source_path=Path(__file__).with_suffix(".fth"))
    output, _, _ = simulation(code, [], disk_path=disk_path)
    return "".join(map(chr, output))


def test_fetch_and_literal_cross_noncontiguous_pages(tmp_path: Path) -> None:
    guest: list[Instruction] = [
        {"opcode": Opcode.LIT, "operand": ord("A")},
        *_CONSOLE,
        {"opcode": Opcode.HALT},
    ]
    install = _program(guest, {0: (0x4000, PTE_U | PTE_X), 128: (0x6000, PTE_U | PTE_X)}, entry=124)
    source = f"{install} {_ROOT} set_ptbr 33 >r 66 124 enter_user emit r> emit"
    assert _run_guest(source, tmp_path / "disk.disk") == "AB!"


def test_forth_handler_loads_from_disk_and_retries_store(tmp_path: Path) -> None:
    disk = tmp_path / "disk.disk"
    MainDisk(disk).write(0x1000, ord("A"))
    guest: list[Instruction] = [
        {"opcode": Opcode.LIT, "operand": ord("Z")},
        {"opcode": Opcode.LIT, "operand": 0x100},
        {"opcode": Opcode.STORE},
        {"opcode": Opcode.LIT, "operand": 0x100},
        {"opcode": Opcode.LOAD},
        *_CONSOLE,
        {"opcode": Opcode.HALT},
    ]
    install = _program(guest, {0: (0x4000, PTE_U | PTE_X)})
    source = f"""
    #include os/pgmem.fth
    variable frame
    : handler
        fault_pc 16 = fault_va 256 = and fault_access 1 = and fault_cause 1 = and
        if [char] F emit else trap_abort then
        pgmem.allocate_page dup -1 = if drop trap_abort then 128 * frame !
        0 begin dup 128 < while
            dup 0x1000 + 0xFFFFFFF3 !
            0xFFFFFFF4 @ over frame @ + !
            4 +
        repeat drop
        frame @ @ emit
        frame @ 7 >> 16 << 0x2F or {_L3 + 8} !
        trap_ret
    ;
    pgmem.init {install}
    ' handler set_fault_vector {_ROOT} set_ptbr
    0 enter_user frame @ @ emit
    """
    assert _run_guest(source, disk) == "FAZZ"


@pytest.mark.parametrize(
    ("guest_instruction", "operand", "fault_va", "cause"),
    [
        (Opcode.SET_PTBR, 0x3000, 8, FaultCause.PRIVILEGED),
        (Opcode.SET_SYSCALL_PAGE, 160, 8, FaultCause.PRIVILEGED),
        (Opcode.SYSRET, 0, 8, FaultCause.PRIVILEGED),
        (Opcode.TLB_FLUSH, 0, 8, FaultCause.PRIVILEGED),
        (Opcode.LOAD, MMIO_DISK_ADDR, MMIO_DISK_ADDR, FaultCause.PERMISSION),
        (Opcode.LOAD, 0x08000000, 0x08000000, FaultCause.INVALID_ADDRESS),
        (Opcode.STORE, 0x80, 0x80, FaultCause.PERMISSION),
    ],
)
def test_fault_can_abort_user_and_return_to_kernel(
    tmp_path: Path, guest_instruction: Opcode, operand: int, fault_va: int, cause: FaultCause
) -> None:
    guest: list[Instruction] = [
        {"opcode": Opcode.LIT, "operand": operand},
        {"opcode": guest_instruction},
        {"opcode": Opcode.HALT},
    ]
    install = _program(guest, {0: (0x4000, PTE_X | PTE_U), 128: (0x6000, PTE_R | PTE_U)})
    source = f"""
    : handler
        fault_va {fault_va} = fault_cause {int(cause)} = and
        if 70 emit then 0x3800 set_ptbr trap_abort
    ;
    {install} ' handler set_fault_vector {_ROOT} set_ptbr
    0 enter_user 0 enter_user 75 emit
    """
    disk = tmp_path / "disk.disk"
    assert _run_guest(source, disk) == "FFK"
    assert not disk.exists()


def _translate_va(mmu: MemoryManagementUnit, va: int, access: MemOp) -> tuple[int | PageFault, int]:
    mmu.begin(va, access)
    for ticks in range(1, 100):
        result = mmu.tick()
        if result is not None:
            assert not mmu.is_busy()
            return result, ticks
    pytest.fail("MMU did not finish")


def test_level_two_leaf_and_alignment() -> None:
    ram = MainMemory()
    ram.write(_ROOT, _pte(_L2, PTE_VALID))
    flags = PTE_VALID | PTE_LEAF | PTE_U | PTE_R
    ram.write(_L2, _pte(0x8000, flags))
    ram.write(_L2 + 4, _pte(0x8080, flags))
    mmu = MemoryManagementUnit(Cache(ram))
    mmu.ptbr = _ROOT
    for va, expected in [
        (0x1234, 0x9234),
        (0x4004, PageFault(0x4004, MemOp.Read, FaultCause.INVALID_PTE)),
    ]:
        result, _ = _translate_va(mmu, va, MemOp.Read)
        assert result == expected


def test_tlb_hit_reuses_page_and_checks_permissions(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="mmu")
    ram = MainMemory()
    ram.write(_ROOT, _pte(_L2, PTE_VALID))
    ram.write(_L2, _pte(_L3, PTE_VALID))
    ram.write(_L3, _pte(0x4000, PTE_LEAF | PTE_R | PTE_U | PTE_VALID))
    mmu = MemoryManagementUnit(Cache(ram))
    mmu.ptbr = _ROOT

    pa, miss_ticks = _translate_va(mmu, 4, MemOp.Read)
    assert pa == 0x4004
    assert miss_ticks > 2
    assert _translate_va(mmu, 8, MemOp.Read) == (0x4008, 2)
    assert _translate_va(mmu, 8, MemOp.Write) == (PageFault(8, MemOp.Write, FaultCause.PERMISSION), 2)
    assert (mmu.tlb_hits, mmu.tlb_misses) == (2, 1)
    assert "MMU read VA=00000004 -> PA=00004004 (TLB miss)" in caplog.messages
    assert "MMU read VA=00000008 -> PA=00004008 (TLB hit)" in caplog.messages


def test_tlb_replaces_entries_and_flushes_when_ptbr_changes() -> None:
    ram = MainMemory()
    flags = PTE_LEAF | PTE_R | PTE_U | PTE_VALID
    ram.write(_ROOT, _pte(_L2, PTE_VALID))
    ram.write(_L2, _pte(_L3, PTE_VALID))
    for vpn in range(9):
        ram.write(_L3 + 4 * vpn, _pte(0x4000 + 128 * vpn, flags))
    ram.write(0x3800, _pte(0x3A00, PTE_VALID))
    ram.write(0x3A00, _pte(0x3C00, PTE_VALID))
    ram.write(0x3C00, _pte(0x7000, flags))
    mmu = MemoryManagementUnit(Cache(ram))
    mmu.ptbr = _ROOT

    for vpn in range(8):
        _translate_va(mmu, 128 * vpn, MemOp.Read)
    assert _translate_va(mmu, 0, MemOp.Read) == (0x4000, 2)
    _translate_va(mmu, 8 * 128, MemOp.Read)
    pa, miss_ticks = _translate_va(mmu, 0, MemOp.Read)
    assert pa == 0x4000
    assert miss_ticks > 2
    mmu.ptbr = 0x3800
    pa, miss_ticks = _translate_va(mmu, 0, MemOp.Read)
    assert pa == 0x7000
    assert miss_ticks > 2


def test_fetch_requires_execute_permission(tmp_path: Path) -> None:
    guest: list[Instruction] = [{"opcode": Opcode.HALT}]
    install = _program(guest, {0: (0x4000, PTE_R | PTE_U)})
    source = f"""
    : handler
        fault_access 2 = fault_cause 2 = and fault_pc 0= and
        if 88 emit then trap_abort
    ;
    {install} ' handler set_fault_vector {_ROOT} set_ptbr 0 enter_user
    """
    assert _run_guest(source, tmp_path / "disk.disk") == "X"


def test_fault_on_literal_value_retries_fetch_from_original_pc(tmp_path: Path) -> None:
    code: list[Instruction] = [
        {"opcode": Opcode.LIT, "operand": ord("A")},
        *_CONSOLE,
        {"opcode": Opcode.HALT},
    ]
    install = _program(code, {0: (0x4000, PTE_U | PTE_X), 128: (0x6000, PTE_U | PTE_X)}, entry=124)
    source = f"""
    : handler
        fault_pc 124 = fault_va 128 = and fault_access 2 = and fault_cause 1 = and
        if 70 emit else trap_abort then
        0xC00033 {_L3 + 4} !
        0x3800 set_ptbr
        trap_ret
    ;
    {install} 0 {_L3 + 4} !
    ' handler set_fault_vector {_ROOT} set_ptbr 124 enter_user 75 emit
    """
    assert _run_guest(source, tmp_path / "disk.disk") == "FAK"


def _install_syscall_guest(source: str) -> str:
    code = translate(source)
    pages = {va: (0x6000 + 2 * va, PTE_U | PTE_X) for va in range(0, len(to_bytes(code)), 128)}
    return _program(code, pages)


def test_syscall_dispatches_physical_slot_and_restores_guest(tmp_path: Path) -> None:
    install = _install_syscall_guest("90 33 >r 1 2 3 0 127 syscall emit 2 3 4 0 0 syscall emit emit r> emit")
    source = f"""
    : combine 2 * + 3 * + 5 * + ;
    : handler 91 >r combine r> drop 0x3800 set_ptbr sysret ;
    {install}
    ' handler 0x5000 ! ' handler 0x51FC ! 160 set_syscall_page
    {_ROOT} set_ptbr
    63 >r 75 0 enter_user emit r> emit
    """
    assert _run_guest(source, tmp_path / "disk.disk") == "8MZ!K?"


@pytest.mark.parametrize(
    ("args", "setup"),
    [
        ("0 0 0 0 0", ""),
        ("0 0 0 0 -1", "160 set_syscall_page"),
        ("0 0 0 0 128", "160 set_syscall_page"),
        ("0 0 0 0 0", "160 set_syscall_page"),
        ("0 0 0 0 0", "3 0x5000 ! 160 set_syscall_page"),
        ("0 0 0 0 0", "0x40000 0x5000 ! 160 set_syscall_page"),
        ("0", "160 set_syscall_page"),
    ],
)
def test_invalid_syscall_exits_guest_and_reports_failure(tmp_path: Path, args: str, setup: str) -> None:
    install = _install_syscall_guest(f"{args} syscall 88 emit")
    source = f"""
    {install} {setup} {_ROOT} set_ptbr
    65 0 enter_user -1 = if 70 emit then emit
    """
    assert _run_guest(source, tmp_path / "disk.disk") == "FA"


def test_syscall_table_must_fit_entirely_in_ram(tmp_path: Path) -> None:
    disk = tmp_path / "disk.disk"
    assert _run_guest("2044 set_syscall_page 65 emit", disk) == "A"
    with pytest.raises(ValueError, match="Invalid syscall page"):
        _run_guest("2045 set_syscall_page", disk)


def test_trap_abort_requires_page_fault_even_in_syscall_handler(tmp_path: Path) -> None:
    install = _install_syscall_guest("0 0 0 0 0 syscall")
    source = f"""
    : handler trap_abort ;
    {install}
    ' handler 0x5000 ! 160 set_syscall_page {_ROOT} set_ptbr 0 enter_user
    """
    with pytest.raises(RuntimeError, match="Page fault handler is not active"):
        _run_guest(source, tmp_path / "disk.disk")


def test_tlb_flush_exposes_pte_update_without_switching_ptbr(tmp_path: Path) -> None:
    va = 0x800
    entry = _L3 + 4 * (va // 128)
    flags = PTE_LEAF | PTE_R | PTE_U | PTE_VALID
    install = _install_syscall_guest(f"{va} @ emit 0 0 0 0 0 syscall drop {va} @ emit")
    source = f"""
    : remap {_pte(0x7080, flags)} {entry} ! tlb_flush 0 sysret ;
    {install}
    {_pte(0x7000, flags)} {entry} ! 65 0x7000 ! 66 0x7080 !
    ' remap 0x5000 ! 160 set_syscall_page {_ROOT} set_ptbr 0 enter_user
    """
    assert _run_guest(source, tmp_path / "disk.disk") == "AB"
