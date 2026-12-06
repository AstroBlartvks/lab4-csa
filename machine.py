"""Модель процессора: DataPath, ControlUnit, simulation.

Архитектура: стековая машина, Neumann, микрокодированный CU, кеш.
Вариант: forth | stack | neum | mc | tick | binary | stream | mem | cstr | prob1 | cache
"""

from __future__ import annotations

import argparse
import json
import logging
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from cache import (
    MMIO_DISK_ADDR,
    MMIO_DISK_DATA,
    MMIO_IN_PORT,
    MMIO_IN_STATUS,
    MMIO_OUT_PORT,
    Cache,
    CacheStats,
    MainDisk,
    MainMemory,
)
from isa import MNEMONICS, Instruction, Opcode, from_bytes, to_bytes
from microcode import (
    MPC_OF_OPCODE,
    MPC_PAGE_FAULT,
    MPC_SYSCALL_ABORT,
    MPROGRAM,
    AbortSyscall,
    AcceptPageFault,
    AluOp,
    AluOpSel,
    CheckSysret,
    DStackPop,
    DStackPush,
    Halt,
    LatchIr,
    LatchMar,
    LatchMdr,
    LatchMpc,
    LatchNos,
    LatchPc,
    LatchSyscallContext,
    LatchSyscallSlot,
    LatchTors,
    LatchTos,
    LoadSyscallArg,
    MarSel,
    MdrSel,
    MemOp,
    MemRequest,
    MpcSel,
    NosSel,
    PcSel,
    RStackPop,
    RStackPush,
    SaveSyscallArg,
    SetUserMode,
    Signal,
    SyscallContextSel,
    SystemControl,
    TorsSel,
    TosSel,
)
from mmu import PAGE_SIZE, ROOT_TABLE_BYTES, FaultCause, MemoryManagementUnit, Mode, PageFault

log = logging.getLogger(__name__)

_MEM_SIZE = 65536
_DS_SIZE = 256
_RS_SIZE = 256
_SYSCALL_COUNT = 128
_SYSCALL_TABLE_BYTES = _SYSCALL_COUNT * 4

_SYSTEM_WRITES = frozenset({Opcode.SET_PTBR, Opcode.SET_FAULT_VECTOR, Opcode.SET_SYSCALL_PAGE})
_FAULT_READS = frozenset({Opcode.FAULT_PC, Opcode.FAULT_VA, Opcode.FAULT_ACCESS, Opcode.FAULT_CAUSE})
_ACCESS_CODE = {MemOp.Read: 0, MemOp.Write: 1, MemOp.Fetch: 2}


@dataclass(slots=True)
class _Stacks:
    ds: list[int] = field(default_factory=lambda: [0] * _DS_SIZE)
    rs: list[int] = field(default_factory=lambda: [0] * _RS_SIZE)
    tos: int = 0
    nos: int = 0
    dsp: int = 0
    tors: int = 0
    rsp: int = 0
    ddepth: int = 0
    rdepth: int = 0


@dataclass(frozen=True)
class _ExecutionContext:
    pc: int
    ptbr: int
    stacks: _Stacks


@dataclass(frozen=True)
class _TrapFrame:
    pc: int
    fault: PageFault
    ptbr: int
    stacks: _Stacks


def _shift_count(value: int) -> int:
    """Интерпретировать счётчик как беззнаковое 32-битное слово."""
    return min(value & 0xFFFFFFFF, 32)


# Таблица арифметических/побитовых ALU-операций
_ALU_OPS: dict[AluOpSel, Callable[[int, int], int]] = {
    AluOpSel.Add: lambda a, b: a + b,
    AluOpSel.Sub: lambda a, b: a - b,
    AluOpSel.Mul: lambda a, b: a * b,
    AluOpSel.Div: lambda a, b: int(a / b),
    AluOpSel.Mod: lambda a, b: a - int(a / b) * b,
    AluOpSel.And: lambda a, b: a & b,
    AluOpSel.Or: lambda a, b: a | b,
    AluOpSel.Shl: lambda a, b: a << _shift_count(b),
    AluOpSel.Shr: lambda a, b: (a & 0xFFFFFFFF) >> _shift_count(b),
    AluOpSel.Sar: lambda a, b: a >> _shift_count(b),
    AluOpSel.Invert: lambda a, b: ~b,  # унарная, a не используется
}


class MMIOController:
    """Контроллер ввода/вывода в стиле memory-mapped (stream).

    Адреса:
      0xFFFFFFF0  IN_PORT   - чтение следующего токена из input-буфера
      0xFFFFFFF1  IN_STATUS - 1 если есть данные, 0 если EOF
      0xFFFFFFF2  OUT_PORT  - запись токена в output-буфер
      0xFFFFFFF3  DISK_ADDR - выбранное байтовое смещение
      0xFFFFFFF4  DISK_DATA - чтение и запись слова по этому смещению
    """

    def __init__(
        self,
        input_tokens: list[int],
        *,
        input_stream: TextIO | None = None,
        output_stream: TextIO | None = None,
        disk_path: Path = Path("disk.disk"),
        trace_output: bool = True,
    ) -> None:
        self._input = list(input_tokens)
        self._input_stream = input_stream
        self._output_stream = output_stream
        self._trace_output = trace_output
        self._disk_path = disk_path
        self._disk_address = 0
        self._disk: MainDisk | None = None
        self.output: list[int] = []

    def read(self, addr: int) -> int:
        """Прочитать из порта. Вызов IN_PORT при пустом буфере → EOFError."""
        if addr == MMIO_IN_PORT:
            self._fill_input()
            if not self._input:
                raise EOFError
            return self._input.pop(0)
        if addr == MMIO_IN_STATUS:
            self._fill_input()
            return 1 if self._input else 0
        if addr == MMIO_DISK_ADDR:
            return self._disk_address
        if addr == MMIO_DISK_DATA:
            return self._disk_device().read(self._disk_address)
        return 0

    def _disk_device(self) -> MainDisk:
        if self._disk is None:
            self._disk = MainDisk(self._disk_path)
        return self._disk

    def _fill_input(self) -> None:
        if self._input or self._input_stream is None:
            return
        line = self._input_stream.readline()
        if line:
            self._input.extend(map(ord, line))
        else:
            self._input_stream = None

    def write(self, addr: int, val: int) -> None:
        """Записать в порт."""
        if addr == MMIO_OUT_PORT:
            self.output.append(val)
            if self._output_stream is not None:
                try:
                    self._output_stream.write(chr(val))
                    self._output_stream.flush()
                except Exception:
                    self._output_stream.write(str(hex(val)))
                    self._output_stream.flush()
                    log.warning("Failed to write to output stream, wrote hex instead")

            if self._trace_output:
                log.debug("output: %d (0x%02X)", val, val & 0xFF)
        elif addr == MMIO_DISK_ADDR:
            self._disk_address = val & 0xFFFFFFFF
        elif addr == MMIO_DISK_DATA:
            self._disk_device().write(self._disk_address, val)

    def is_eof(self) -> bool:
        """True если входной буфер исчерпан."""
        return not self._input and self._input_stream is None


class DataPath:
    """Тракт данных стековой машины.

    Методы соответствуют сигналам из MICROCODE.md раздел 2.
    Каждый метод исполняется за один такт.

    >>> from cache import Cache, MainMemory
    >>> ram = MainMemory(); cache = Cache(ram)
    >>> dp = DataPath(cache)
    >>> dp.flag_z
    True
    >>> dp.mdr = 42; dp.latch_tos(TosSel.FromMdr)
    >>> dp.tos
    42
    >>> dp.flag_z
    False
    """

    def __init__(self, cache: Cache) -> None:
        self._cache = cache
        # Регистры
        self.pc: int = 0
        self.ir: int = 0
        self.tos: int = 0
        self.nos: int = 0
        self.dsp: int = 0
        self.tors: int = 0
        self.rsp: int = 0
        self.mar: int = 0
        self.mdr: int = 0
        self._alu_result: int = 0

        self.UMmode = Mode.M
        self.PgFltH = False
        self.mmu = MemoryManagementUnit(cache)

        self._ds: list[int] = [0] * _DS_SIZE
        self._rs: list[int] = [0] * _RS_SIZE
        self._dstack_depth = 0
        self._rstack_depth = 0

    @property
    def flag_z(self) -> bool:
        """Zero: TOS == 0."""
        return self.tos == 0

    @property
    def flag_n(self) -> bool:
        """Negative: TOS < 0."""
        return self.tos < 0

    @property
    def ir_operand(self) -> int:
        """24-битный операнд из IR."""
        return self.ir & 0x00FFFFFF

    def latch_pc(self, sel: PcSel) -> None:
        """PC <- (sel). Адресация байтовая: следующее слово = PC+4."""
        if sel == PcSel.Next:
            self.pc += 4
        elif sel == PcSel.Jmp:
            self.pc = self.ir_operand
        elif sel == PcSel.Jz and self.flag_z:
            self.pc = self.ir_operand
        elif sel == PcSel.FromTors:
            self.pc = self.tors
        elif sel == PcSel.FromTos:
            self.pc = self.tos
        elif sel == PcSel.FromMdr:
            self.pc = self.mdr

    def latch_ir(self) -> None:
        """IR <- MDR."""
        self.ir = self.mdr

    def latch_mar(self, sel: MarSel) -> None:
        """MAR <- (sel)."""
        if sel == MarSel.FromPc:
            self.mar = self.pc
        elif sel == MarSel.FromTos:
            self.mar = self.tos

    def latch_mdr(self, sel: MdrSel) -> None:
        """MDR <- (sel)."""
        if sel == MdrSel.FromMem:
            raw = self._cache.response()
            # Знаковое расширение
            self.mdr = (raw + 0x80000000) % 0x100000000 - 0x80000000
        elif sel == MdrSel.FromNos:
            self.mdr = self.nos
        elif sel == MdrSel.FromTos:
            self.mdr = self.tos

    def latch_tos(self, sel: TosSel) -> None:
        """TOS <- (sel)."""
        if sel == TosSel.FromAlu:
            self.tos = self._alu_result
        elif sel == TosSel.FromMdr:
            self.tos = self.mdr
        elif sel == TosSel.FromNos:
            self.tos = self.nos
        elif sel == TosSel.FromTors:
            self.tos = self.tors

    def latch_nos(self, sel: NosSel) -> None:
        """NOS <- (sel). Только для SWAP (без push/pop)."""
        if sel == NosSel.FromTos:
            self.nos = self.tos
        elif sel == NosSel.FromMdr:
            self.nos = self.mdr

    def latch_tors(self, sel: TorsSel) -> None:
        """TORS <- (sel)."""
        if sel == TorsSel.FromPc:
            self.tors = self.pc
        elif sel == TorsSel.FromTos:
            self.tors = self.tos

    def data_stack(self) -> list[int]:
        """Return the data stack from top to bottom."""
        stack = [self.tos, self.nos][: self._dstack_depth]
        stack.extend(self._ds[(self.dsp - 1 - i) % _DS_SIZE] for i in range(self._dstack_depth - 2))
        return stack

    def has_data(self, count: int) -> bool:
        return self._dstack_depth >= count

    def return_stack(self) -> list[int]:
        """Return the return stack from top to bottom."""
        return [self._rs[(self.rsp - 1 - i) % _RS_SIZE] for i in range(self._rstack_depth)]

    def dstack_push(self) -> None:
        """DS_SRAM[DSP] <- NOS; DSP++; NOS <- TOS."""
        self._ds[self.dsp] = self.nos
        self.dsp = (self.dsp + 1) & 0xFF
        self._dstack_depth = min(self._dstack_depth + 1, _DS_SIZE + 2)
        self.nos = self.tos

    def dstack_pop(self) -> None:
        """DSP--; NOS <- DS_SRAM[DSP]."""
        self.dsp = (self.dsp - 1) & 0xFF
        self._dstack_depth = max(self._dstack_depth - 1, 0)
        self.nos = self._ds[self.dsp]

    def rstack_push(self) -> None:
        """RS_SRAM[RSP] <- TORS; RSP++."""
        self._rs[self.rsp] = self.tors
        self.rsp = (self.rsp + 1) & 0xFF
        self._rstack_depth = min(self._rstack_depth + 1, _RS_SIZE)

    def rstack_pop(self) -> None:
        """RSP <- RSP-1; TORS <- RS_SRAM[RSP-1]."""
        self.rsp = (self.rsp - 1) & 0xFF
        self._rstack_depth = max(self._rstack_depth - 1, 0)
        self.tors = self._rs[(self.rsp - 1) & 0xFF]

    def alu_op(self, op: AluOpSel) -> None:
        """Вычислить ALU(NOS op TOS), результат в _alu_result."""
        self._alu_result = self._alu(op, self.nos, self.tos)

    def save_stacks(self) -> _Stacks:
        return _Stacks(
            self._ds,
            self._rs,
            self.tos,
            self.nos,
            self.dsp,
            self.tors,
            self.rsp,
            self._dstack_depth,
            self._rstack_depth,
        )

    def load_stacks(self, stacks: _Stacks) -> None:
        self._ds, self._rs = stacks.ds, stacks.rs
        self.tos, self.nos, self.dsp = stacks.tos, stacks.nos, stacks.dsp
        self.tors, self.rsp = stacks.tors, stacks.rsp
        self._dstack_depth, self._rstack_depth = stacks.ddepth, stacks.rdepth

    def pop(self) -> int:
        value = self.tos
        self.latch_tos(TosSel.FromNos)
        self.dstack_pop()
        return value

    def mem_request(self, op: MemOp) -> bool:
        """Return False if MMU has to finish the request on later ticks."""
        addr = self.mar & 0xFFFFFFFF
        if self.UMmode == Mode.U:
            self.mmu.begin(addr, op)
            return False
        self.physical_request(op, addr)
        return True

    def physical_request(self, op: MemOp, addr: int) -> None:
        if op == MemOp.Write:
            self._cache.request(addr, "write", data=self.mdr)
        else:
            self._cache.request(addr, "read")

    def _alu(self, op: AluOpSel, a: int, b: int) -> int:
        """Вычислить ALU-операцию. Результат - знаковое 32-битное."""
        if op == AluOpSel.Eq:
            return -1 if a == b else 0
        if op == AluOpSel.Lt:
            return -1 if a < b else 0
        if op == AluOpSel.Gt:
            return -1 if a > b else 0
        raw = _ALU_OPS[op](a, b)
        return (raw + 0x80000000) % 0x100000000 - 0x80000000


class ControlUnit:
    """Микрокодированный блок управления.

    Один такт = одна микроинструкция из MPROGRAM[mpc].
    Текущий mPC ждёт завершения запроса MMU или кеша.
    """

    def __init__(self, dp: DataPath, cache: Cache) -> None:
        self._dp = dp
        self._cache = cache
        self.mpc: int = 0
        self._instruction_pc = 0
        self._waiting: tuple[MemOp, list[Signal]] | None = None
        self._pending_fault: PageFault | None = None
        self._fault_vector: int | None = None
        self._kernel: _ExecutionContext | None = None
        self._trap: _TrapFrame | None = None
        self._syscall_page: int | None = None
        self._syscall_context: _ExecutionContext | None = None
        self._syscall_stacks = _Stacks()
        self._syscall_args = [0] * 4

    def tick(self) -> bool:
        """Advance the CU, accepting a pending fault before any stall."""
        if self._dp.PgFltH:
            self.mpc = MPC_PAGE_FAULT
            self._dp.PgFltH = False
            return True
        if self._waiting is not None:
            return self._tick_mmu()
        if self._cache.is_busy():
            self._cache.tick()
            return True
        if self.mpc == 0:
            self._instruction_pc = self._dp.pc
        return self._execute_uinstr(MPROGRAM[self.mpc])

    def _tick_mmu(self) -> bool:
        assert self._waiting is not None
        result = self._dp.mmu.tick()
        if result is None:
            return True
        op, continuation = self._waiting
        self._waiting = None
        if isinstance(result, PageFault):
            self._queue_fault(result)
            return True
        self._dp.physical_request(op, result)
        return self._execute_uinstr(continuation)

    def _execute_uinstr(self, signals: list[Signal]) -> bool:
        """Finish a microinstruction or suspend at its memory request."""
        mpc_signal: LatchMpc | None = None
        for index, sig in enumerate(signals):
            if isinstance(sig, LatchMpc):
                mpc_signal = sig
            elif isinstance(sig, Halt):
                return self._halt()
            elif isinstance(sig, MemRequest):
                if not self._dp.mem_request(sig.op):
                    self._waiting = (sig.op, signals[index + 1 :])
                    return True
            else:
                self._apply(sig)

        if mpc_signal is not None and not self._dp.PgFltH:
            self._apply_mpc(mpc_signal)
        return True

    def _halt(self) -> bool:
        if self._dp.UMmode == Mode.M:
            return False
        self._finish_user()
        self.mpc = 0
        return True

    def _apply(self, sig: Signal) -> None:
        """Диспетчеризация сигнала на DataPath."""
        dp = self._dp
        if isinstance(sig, LatchPc):
            dp.latch_pc(sig.sel)
        elif isinstance(sig, LatchIr):
            dp.latch_ir()
        elif isinstance(sig, LatchMar):
            dp.latch_mar(sig.sel)
        elif isinstance(sig, LatchMdr):
            dp.latch_mdr(sig.sel)
        elif isinstance(sig, LatchTos):
            dp.latch_tos(sig.sel)
        else:
            self._apply_stack_mem(sig)

    def _apply_stack_mem(self, sig: Signal) -> None:
        """LatchNos/Tors, АЛУ, системные сигналы и стековые операции."""
        dp = self._dp
        if isinstance(sig, LatchNos):
            dp.latch_nos(sig.sel)
        elif isinstance(sig, LatchTors):
            dp.latch_tors(sig.sel)
        elif isinstance(sig, AluOp):
            dp.alu_op(sig.op)
        elif isinstance(sig, SystemControl):
            self._system_control(sig.op)
        elif isinstance(sig, AcceptPageFault):
            self._accept_page_fault()
        elif isinstance(sig, SetUserMode):
            dp.UMmode = Mode.U if sig.enabled else Mode.M
        else:
            self._apply_stacks(sig)

    def _apply_stacks(self, sig: Signal) -> None:
        """DStack/RStack push/pop."""
        dp = self._dp
        if isinstance(sig, DStackPush):
            dp.dstack_push()
        elif isinstance(sig, DStackPop):
            dp.dstack_pop()
        elif isinstance(sig, RStackPush):
            dp.rstack_push()
        elif isinstance(sig, RStackPop):
            dp.rstack_pop()
        else:
            self._apply_syscall(sig)

    def _apply_syscall(self, sig: Signal) -> None:
        dp = self._dp
        if isinstance(sig, LatchSyscallSlot):
            assert self._syscall_page is not None
            dp.mar = self._syscall_page * PAGE_SIZE + dp.tos * 4
        elif isinstance(sig, SaveSyscallArg):
            self._syscall_args[sig.index] = dp.tos
        elif isinstance(sig, LoadSyscallArg):
            dp.tos = self._syscall_args[sig.index]
        elif isinstance(sig, LatchSyscallContext):
            self._latch_syscall_context(sig.sel)
        elif isinstance(sig, CheckSysret):
            self._check_sysret()
        elif isinstance(sig, AbortSyscall):
            self._finish_user()
            dp.dstack_push()
            dp.tos = -1

    def _apply_mpc(self, sig: LatchMpc) -> None:
        if sig.sel == MpcSel.Zero:
            self.mpc = 0
        elif sig.sel == MpcSel.Next:
            self.mpc += 1
        elif sig.sel == MpcSel.Opcode:
            self._dispatch_opcode()
        elif sig.sel == MpcSel.SyscallCheck:
            self._check_syscall()
        elif sig.sel == MpcSel.SyscallTarget:
            target = self._dp.mdr
            valid = 0 < target < self._cache.memory_size and target % 4 == 0
            self.mpc = self.mpc + 1 if valid else MPC_SYSCALL_ABORT

    def _dispatch_opcode(self) -> None:
        try:
            self.mpc = MPC_OF_OPCODE[Opcode(self._dp.ir >> 24)]
        except ValueError:
            if self._dp.UMmode == Mode.M:
                raise
            self._queue_fault(PageFault(self._instruction_pc, MemOp.Fetch, FaultCause.ILLEGAL_INSTRUCTION))

    def _queue_fault(self, fault: PageFault) -> None:
        assert self._pending_fault is None
        self._pending_fault = fault
        self._dp.PgFltH = True
        log.debug(
            "PageFault: PC=0x%08X VA=0x%08X %s %s", self._instruction_pc, fault.va, fault.access.value, fault.cause.name
        )

    def _accept_page_fault(self) -> None:
        fault = self._pending_fault
        assert fault is not None
        assert self._trap is None
        if self._fault_vector is None:
            message = f"Unhandled page fault: {fault.cause.name}, VA={fault.va:#x}"
            raise RuntimeError(message)
        dp = self._dp
        self._trap = _TrapFrame(self._instruction_pc, fault, dp.mmu.ptbr, dp.save_stacks())
        self._pending_fault = None
        dp.load_stacks(_Stacks())
        dp.UMmode, dp.pc = Mode.M, self._fault_vector

    def _system_control(self, op: Opcode) -> None:
        if self._dp.UMmode == Mode.U:
            self._queue_fault(PageFault(self._instruction_pc, MemOp.Fetch, FaultCause.PRIVILEGED))
        elif op in _SYSTEM_WRITES:
            self._write_system_register(op)
        elif op in _FAULT_READS:
            self._read_fault_register(op)
        elif op == Opcode.ENTER_USER:
            self._enter_user()
        elif op == Opcode.TRAP_RET:
            self._return_from_trap()
        elif op == Opcode.TLB_FLUSH:
            self._dp.mmu.flush_tlb()
        else:
            self._require_trap()
            self._finish_user()

    def _write_system_register(self, op: Opcode) -> None:
        dp = self._dp
        value = dp.tos
        if op == Opcode.SET_PTBR:
            if value < 0 or value % PAGE_SIZE or value + ROOT_TABLE_BYTES > self._cache.memory_size:
                message = f"Invalid PTBR: {value:#x}"
                raise ValueError(message)
            dp.mmu.ptbr = value
        elif op == Opcode.SET_SYSCALL_PAGE:
            if value < 0 or value * PAGE_SIZE + _SYSCALL_TABLE_BYTES > self._cache.memory_size:
                message = f"Invalid syscall page: {value}"
                raise ValueError(message)
            self._syscall_page = value
        else:
            if not 0 <= value < self._cache.memory_size or value % 4:
                message = f"Invalid fault vector: {value:#x}"
                raise ValueError(message)
            self._fault_vector = value
        dp.pop()

    def _require_trap(self) -> _TrapFrame:
        if self._trap is None:
            message = "Page fault handler is not active"
            raise RuntimeError(message)
        return self._trap

    def _read_fault_register(self, op: Opcode) -> None:
        frame = self._require_trap()
        value = {
            Opcode.FAULT_PC: frame.pc,
            Opcode.FAULT_VA: frame.fault.va,
            Opcode.FAULT_ACCESS: _ACCESS_CODE[frame.fault.access],
            Opcode.FAULT_CAUSE: int(frame.fault.cause),
        }[op]
        self._dp.dstack_push()
        self._dp.tos = (value + 0x80000000) % 0x100000000 - 0x80000000

    def _check_syscall(self) -> None:
        dp = self._dp
        if dp.UMmode != Mode.U:
            message = "SYSCALL requires user mode"
            raise RuntimeError(message)
        valid = self._syscall_page is not None and dp.has_data(5) and 0 <= dp.tos < _SYSCALL_COUNT
        self.mpc = self.mpc + 1 if valid else MPC_SYSCALL_ABORT

    def _latch_syscall_context(self, sel: SyscallContextSel) -> None:
        dp = self._dp
        if sel == SyscallContextSel.Save:
            self._syscall_context = _ExecutionContext(dp.pc, dp.mmu.ptbr, dp.save_stacks())
        elif sel == SyscallContextSel.HandlerStacks:
            dp.load_stacks(self._syscall_stacks)
        else:
            context = self._syscall_context
            assert context is not None
            if sel == SyscallContextSel.GuestStacks:
                dp.load_stacks(context.stacks)
            else:
                dp.pc, dp.mmu.ptbr = context.pc, context.ptbr
                self._syscall_context = None

    def _check_sysret(self) -> None:
        dp = self._dp
        if dp.UMmode == Mode.U:
            self._queue_fault(PageFault(self._instruction_pc, MemOp.Fetch, FaultCause.PRIVILEGED))
        elif self._syscall_context is None:
            message = "SYSRET requires an active syscall"
            raise RuntimeError(message)
        elif not dp.has_data(1):
            message = "SYSRET requires a result on the handler data stack"
            raise RuntimeError(message)

    def _enter_user(self) -> None:
        if self._kernel is not None:
            message = "A user context is already active"
            raise RuntimeError(message)
        dp = self._dp
        entry = dp.pop() & 0xFFFFFFFF
        self._kernel = _ExecutionContext(dp.pc, dp.mmu.ptbr, dp.save_stacks())
        dp.load_stacks(_Stacks())
        dp.pc, dp.UMmode = entry, Mode.U

    def _return_from_trap(self) -> None:
        frame = self._require_trap()
        dp = self._dp
        dp.mmu.ptbr = frame.ptbr
        dp.load_stacks(frame.stacks)
        dp.pc, dp.UMmode = frame.pc, Mode.U
        self._trap = None

    def _finish_user(self) -> None:
        context = self._kernel
        assert context is not None
        dp = self._dp
        dp.mmu.ptbr = context.ptbr
        dp.load_stacks(context.stacks)
        dp.pc, dp.UMmode = context.pc, Mode.M
        self._kernel = None
        self._trap = None
        self._syscall_context = None


class _InstructionTrace:
    def __init__(self, dp: DataPath, cu: ControlUnit, symbols: dict[int, str]) -> None:
        self._dp = dp
        self._cu = cu
        self._symbols = symbols
        self._start_tick = 0
        self._start_pc = 0
        self._input_line: list[str] = []
        self._command_width = max(
            28, max((len(f"EXECUTE {name} ({addr})") for addr, name in symbols.items()), default=0)
        )
        log.debug(
            "%8s | %6s | %5s | %-*s | %-31s | %s",
            "TICK",
            "PC",
            "TICKS",
            self._command_width,
            "COMMAND",
            "DStack (top first)",
            "RStack (top first)",
        )

    def tick(self, ticks: int) -> bool:
        if self._cu.mpc == 0:
            self._start_tick = ticks
            self._start_pc = self._dp.pc

        entering_trap = self._cu.mpc == MPC_PAGE_FAULT
        running = self._cu.tick()
        if not entering_trap and (not running or self._cu.mpc == 0):
            opcode = Opcode(self._dp.ir >> 24)
            log.debug(
                "%8d | %6d | %5d | %-*s | DStack %-24s | RStack %s",
                self._start_tick,
                self._start_pc,
                ticks - self._start_tick + 1,
                self._command_width,
                self._command(opcode),
                self._dp.data_stack(),
                self._dp.return_stack(),
            )
            if opcode == Opcode.LOAD and (self._dp.mar & 0xFFFFFFFF) == MMIO_IN_PORT:
                self._log_input(self._dp.tos)
        return running

    def _command(self, opcode: Opcode) -> str:
        mnemonic = MNEMONICS[opcode]
        if opcode == Opcode.LIT:
            return f"{mnemonic} {self._dp.tos}"
        if opcode in (Opcode.CALL, Opcode.JMP, Opcode.JZ):
            target = self._dp.ir_operand
        elif opcode in (Opcode.EXECUTE, Opcode.RET):
            target = self._dp.pc
        else:
            return mnemonic
        word = self._symbols.get(target)
        return f"{mnemonic} {word} ({target})" if word else f"{mnemonic} {target}"

    def _log_input(self, value: int) -> None:
        if value == 10:
            log.debug("INPUT  %r", "".join(self._input_line).removesuffix("\r"))
            self._input_line.clear()
        else:
            self._input_line.append(chr(value) if 0 <= value <= 0x10FFFF else "\ufffd")


def simulation(
    code: list[Instruction],
    input_tokens: list[int],
    limit: int = 1_000_000,
    *,
    input_stream: TextIO | None = None,
    output_stream: TextIO | None = None,
    dump_path: Path | None = None,
    disk_path: Path = Path("disk.disk"),
    instruction_trace: bool = False,
    symbols: dict[int, str] | None = None,
) -> tuple[list[int], int, CacheStats]:
    """Запустить симуляцию. Вернуть (output, ticks, cache_stats).

    >>> code: list[Instruction] = [{"opcode": Opcode.LIT, "operand": 42}, {"opcode": Opcode.HALT, "operand": 0}]
    >>> output, ticks, stats = simulation(code, [])
    >>> output
    []
    >>> ticks > 0
    True
    >>> stats.hits >= 0
    True
    """
    ram = MainMemory(_MEM_SIZE)
    mmio = MMIOController(
        input_tokens,
        input_stream=input_stream,
        output_stream=output_stream,
        disk_path=disk_path,
        trace_output=not instruction_trace,
    )
    cache = Cache(ram, mmio=mmio)
    dp = DataPath(cache)
    cu = ControlUnit(dp, cache)

    binary = to_bytes(code)
    n = len(binary) // 4
    words = list(struct.unpack(f">{n}I", binary))
    ram.load_image(words)

    ticks = 0
    running = True
    trace = _InstructionTrace(dp, cu, symbols or {}) if instruction_trace and log.isEnabledFor(logging.DEBUG) else None
    try:
        while running and ticks < limit:
            if trace is None:
                if log.isEnabledFor(logging.DEBUG):
                    mnem = _mnemonic_of_ir(ram.read(dp.pc)) if cu.mpc == 0 and dp.UMmode == Mode.M else ""
                    log.debug(
                        "TICK:%4d PC:%4d mPC:%2d TOS:%10d NOS:%10d  %s",
                        ticks,
                        dp.pc,
                        cu.mpc,
                        dp.tos,
                        dp.nos,
                        mnem,
                    )
                running = cu.tick()
            else:
                running = trace.tick(ticks)
            ticks += 1
    except EOFError:
        log.warning("Input buffer exhausted (EOF)")

    if ticks >= limit:
        log.warning("Simulation limit reached (%d ticks)", limit)

    dp.mmu.log_tlb_stats()

    if dump_path is not None:
        dump_path.write_text(
            "".join(
                f"{index * 4:08X}: {word & 0xFFFFFFFF:08X}  "
                f"|{''.join(chr(b) if 32 <= b < 127 else '.' for b in (word & 0xFFFFFFFF).to_bytes(4, 'big'))}|\n"
                for index, word in enumerate(cache.snapshot())
            ),
            encoding="ascii",
        )

    log.info(
        "output chars: %d" if instruction_trace else "output: %r",
        len(mmio.output) if instruction_trace else mmio.output,
    )
    log.info("ticks: %d", ticks)
    log.info(
        "cache: hits=%d misses=%d writebacks=%d",
        cache.stats.hits,
        cache.stats.misses,
        cache.stats.writebacks,
    )
    return mmio.output, ticks, cache.stats


def _mnemonic_of_ir(ir: int) -> str:
    try:
        return MNEMONICS[Opcode(ir >> 24)]
    except (ValueError, KeyError):
        return f"???(0x{ir:08X})"


def main() -> None:
    """Запуск симуляции из командной строки."""
    parser = argparse.ArgumentParser(description="Run the Forth stack machine simulator.")
    parser.add_argument("program", type=Path, help="compiled program (.bin)")
    input_mode = parser.add_mutually_exclusive_group(required=True)
    input_mode.add_argument("input_file", type=Path, nargs="?", help="UTF-8 input file")
    input_mode.add_argument("--interactive", action="store_true", help="read and write directly in the terminal")
    parser.add_argument("--log", action="store_true", help="send the execution trace to stderr")
    parser.add_argument("--log-file", type=Path, help="write the execution trace to a file")
    parser.add_argument(
        "--trace-instructions", action="store_true", help="log instructions instead of individual ticks"
    )
    parser.add_argument("--symbols", type=Path, help="Forth word addresses exported by the translator")
    parser.add_argument("--dump", type=Path, help="write the final memory dump to a file")
    parser.add_argument("--disk", type=Path, default=Path("disk.disk"), help="path to the 1 MiB disk image")
    args = parser.parse_args()

    if args.log or args.log_file is not None:
        logging.basicConfig(
            level=logging.INFO if args.trace_instructions else logging.DEBUG,
            format="%(message)s"
            if args.trace_instructions
            else "%(levelname)-7s %(module)s:%(funcName)-13s %(message)s",
            filename=args.log_file,
            filemode="w",
            encoding="utf-8",
        )

    if args.trace_instructions:
        log.setLevel(logging.DEBUG)
        logging.getLogger("mmu").setLevel(logging.DEBUG)
    symbols = (
        {int(addr): name for addr, name in json.loads(args.symbols.read_text(encoding="utf-8")).items()}
        if args.symbols
        else None
    )
    code = from_bytes(args.program.read_bytes())
    input_tokens = list(map(ord, args.input_file.read_text(encoding="utf-8"))) if args.input_file is not None else []
    output, ticks, stats = simulation(
        code,
        input_tokens,
        input_stream=sys.stdin if args.interactive else None,
        output_stream=sys.stdout if args.interactive else None,
        dump_path=args.dump,
        disk_path=args.disk,
        instruction_trace=args.trace_instructions,
        symbols=symbols,
        limit=1_000_000_000,
    )
    if not args.interactive:
        print("".join(chr(v) for v in output))
    elif output and output[-1] != 10:
        print()
    print(f"ticks: {ticks}")
    print(f"cache: hits={stats.hits} misses={stats.misses} writebacks={stats.writebacks}")


if __name__ == "__main__":
    main()
