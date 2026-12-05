from pathlib import Path
from struct import iter_unpack

import pytest

from cache import Cache, MainDisk, MainMemory
from isa import Instruction, Opcode, to_bytes
from machine import MMIO_DISK_ADDR, MMIO_OUT_PORT, simulation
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


def _pte(pa: int, flags: int, shift: int = 7) -> int:
    return (pa >> shift) << 16 | flags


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
        (Opcode.LOAD, MMIO_DISK_ADDR, MMIO_DISK_ADDR, FaultCause.PERMISSION),
        (Opcode.LOAD, 0x10000000, 0x10000000, FaultCause.INVALID_ADDRESS),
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
        if 70 emit then 256 set_pgsize trap_abort
    ;
    {install} ' handler set_fault_vector {_ROOT} set_ptbr
    0 enter_user 0 enter_user 75 emit
    """
    disk = tmp_path / "disk.disk"
    assert _run_guest(source, disk) == "FFK"
    assert not disk.exists()


@pytest.mark.parametrize(("shift", "frame"), [(7, 0x8000), (8, 0x10000)])
def test_level_two_leaf_and_alignment(shift: int, frame: int) -> None:
    ram = MainMemory()
    ram.write(_ROOT, _pte(_L2, PTE_VALID, shift))
    flags = PTE_VALID | PTE_LEAF | PTE_U | PTE_R
    ram.write(_L2, _pte(frame, flags, shift))
    ram.write(_L2 + 4, _pte(frame + (1 << shift), flags, shift))
    mmu = MemoryManagementUnit(Cache(ram))
    mmu.page_shift = shift
    mmu.ptbr = _ROOT
    for va, expected in [
        (0x1234, frame + 0x1234),
        ((1 << (shift + 7)) + 4, PageFault((1 << (shift + 7)) + 4, MemOp.Read, FaultCause.INVALID_PTE)),
    ]:
        mmu.begin(va, MemOp.Read)
        result = None
        for _ in range(100):
            result = mmu.tick()
            if result is not None:
                break
        assert result == expected
        assert not mmu.is_busy()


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
        256 set_pgsize
        trap_ret
    ;
    {install} 0 {_L3 + 4} !
    ' handler set_fault_vector {_ROOT} set_ptbr 124 enter_user 75 emit
    """
    assert _run_guest(source, tmp_path / "disk.disk") == "FAK"
