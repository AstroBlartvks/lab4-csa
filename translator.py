"""Транслятор Forth -> бинарный машинный код стековой машины.

Этапы: tokenize -> _compile_tokens -> layout -> emit.
CLI: translator.py <source.fth> <target.bin> [--org ADDRESS] [--debug] [--symbols]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import ChainMap
from collections.abc import Callable, Container, Iterator
from dataclasses import dataclass
from pathlib import Path

from forth_syntax import (
    CHAR_PREFIX,
    MAX_IMAGE,
    MEMORY_SCOPE,
    MEMORY_WORDS,
    PRIMITIVES,
    Layout,
    align_up,
    array_layout,
    indexed,
    member,
    memory_helpers,
    name_and_index,
    read_character_literal,
    structure_layout,
)
from forth_syntax import (
    _TranslateError as _TranslateError,
)
from isa import Instruction, Opcode, to_bytes, to_hex

_MMIO_OUT = 0xFFFFFFF2
_MMIO_IN = 0xFFFFFFF0
_OPERAND_TOKS = frozenset({":", "variable", "constant", "'", "[char]"})
_DIRECTIVE_OPERANDS = {"#include": 1, "usenamespace": 1, "static_string": 2, "#define": 2}


def _is_str_prefix(source: str, i: int) -> bool:
    return source[i : i + 3] in ('." ', 'S" ')


def _skip_block_comment(source: str, i: int) -> int:
    end = source.find(")", i)
    return end + 1 if end != -1 else len(source)


def _skip_line_comment(source: str, i: int) -> int:
    end = source.find("\n", i)
    return end + 1 if end != -1 else len(source)


def _read_string_token(source: str, i: int) -> tuple[str, int]:
    rest_start = i + 3
    end = source.find('"', rest_start)
    end = end + 1 if end != -1 else len(source)
    return source[i:end], end


def _read_token(source: str, i: int, quote_directive: str | None) -> tuple[str, int]:
    literal = CHAR_PREFIX.match(source, i)
    if literal is not None:
        return read_character_literal(source, literal.end(), literal[1])
    if quote_directive is not None and source[i] == '"':
        end = source.find('"', i + 1)
        if end == -1:
            message = f"Незакрытая кавычка после {quote_directive}"
            raise _TranslateError(message)
        return source[i : end + 1], end + 1

    if _is_str_prefix(source, i):
        return _read_string_token(source, i)

    end = i + 1
    while end < len(source) and source[end] not in " \t\n\r":
        end += 1
    return source[i:end], end


def tokenize(source: str) -> list[str]:
    """Разбить исходник Forth на список токенов.

    >>> tokenize("2 3 +")
    ['2', '3', '+']
    >>> tokenize("\\\\ comment\\n4 5")
    ['4', '5']
    >>> tokenize('." hello"')
    ['." hello"']
    >>> tokenize('S" hi" drop')
    ['S" hi"', 'drop']
    >>> tokenize("( this is a comment ) 1")
    ['1']
    """
    tokens: list[str] = []
    i = 0
    n = len(source)
    pending_operands = 0
    quote_directive: str | None = None
    while i < n:
        ch = source[i]
        prev_ws = i == 0 or source[i - 1] in " \t\n\r"

        if ch in " \t\n\r":
            i += 1
        elif ch == "(" and prev_ws:
            i = _skip_block_comment(source, i + 1)
        elif ch == "\\" and prev_ws:
            i = _skip_line_comment(source, i + 1)
        else:
            tok, i = _read_token(source, i, quote_directive if pending_operands == 1 else None)
            tokens.append(tok)
            if pending_operands:
                pending_operands -= 1
            else:
                pending_operands = _DIRECTIVE_OPERANDS.get(tok, int(tok.lower() in _OPERAND_TOKS))
                quote_directive = tok if tok in ("#include", "static_string") else None
    return tokens


_Symbol = tuple[str, str]


@dataclass(frozen=True)
class _Scope:
    namespace: str = ""
    opened: frozenset[str] = frozenset()

    def qualify(self, name: str) -> _Symbol:
        return self.namespace, name

    def resolve(self, name: str, symbols: Container[_Symbol]) -> _Symbol | None:
        local = self.qualify(name)
        if local in symbols:
            return local

        namespace, _, word = name.rpartition(".")
        while namespace:
            if (namespace, word) in symbols:
                return namespace, word
            namespace, _, suffix = namespace.rpartition(".")
            word = f"{suffix}.{word}"

        matches = [(ns, name) for ns in self.opened if (ns, name) in symbols]
        if len(matches) > 1:
            choices = ", ".join(f"{ns}.{word}" for ns, word in sorted(matches))
            message = f"Неоднозначное слово {name!r}: {choices}"
            raise _TranslateError(message)
        return matches[0] if matches else None


def _read_operand(tokens: Iterator[str], tok: str) -> str:
    operand = next(tokens, None)
    if operand is None:
        message = f"Ожидался аргумент после {tok}"
        raise _TranslateError(message)
    return operand


def _expand_static_string(tokens: Iterator[str]) -> tuple[str, ...]:
    name = _read_operand(tokens, "static_string")
    literal = _read_operand(tokens, f"static_string {name}")
    if len(literal) < 2 or literal[0] != '"' or literal[-1] != '"':
        message = f"Ожидалась строка в кавычках после static_string {name}"
        raise _TranslateError(message)
    return "variable", name, f'S" {literal[1:]}', name, "!"


def _expand_define(tokens: Iterator[str]) -> tuple[str, ...]:
    name = _read_operand(tokens, "#define")
    value = _read_operand(tokens, f"#define {name}")
    try:
        int(value, 0)
    except ValueError as exc:
        message = f"#define {name}: ожидалось число, получено {value!r}"
        raise _TranslateError(message) from exc
    return value, "constant", name


def _include_tokens(
    path: Path,
    included: dict[str, Path],
    stack: tuple[Path, ...],
) -> Iterator[tuple[str, _Scope]]:
    path = path.resolve()
    if path in stack:
        chain = " -> ".join(file.name for file in (*stack, path))
        message = f"Циклический #include: {chain}"
        raise _TranslateError(message)

    namespace = path.stem
    previous = included.get(namespace)
    if previous == path:
        return
    if previous is not None:
        message = f"Пространство имён {namespace!r} занято файлами {previous} и {path}"
        raise _TranslateError(message)

    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        message = f"Ошибка чтения #include {path}: {exc}"
        raise _TranslateError(message) from exc

    included[namespace] = path
    yield from _scoped_tokens(iter(tokenize(source)), path, _Scope(namespace), included, (*stack, path))


def _scoped_tokens(  # noqa: C901
    tokens: Iterator[str],
    path: Path | None,
    scope: _Scope,
    included: dict[str, Path],
    stack: tuple[Path, ...],
) -> Iterator[tuple[str, _Scope]]:
    directory = path.parent if path is not None else Path.cwd()
    in_def = False
    for tok in tokens:
        if tok == "#include":
            if in_def:
                message = "#include допускается только вне определения слова"
                raise _TranslateError(message)
            operand = _read_operand(tokens, tok)
            filename = operand[1:-1] if operand.startswith('"') else operand
            yield from _include_tokens(directory / filename, included, stack)
            continue
        if tok == "usenamespace":
            namespace = _read_operand(tokens, tok)
            if namespace not in included:
                message = f"Пространство имён {namespace!r} ещё не подключено"
                raise _TranslateError(message)
            scope = _Scope(scope.namespace, scope.opened | {namespace})
            continue
        if tok == "static_string":
            if in_def:
                message = "static_string допускается только вне определения слова"
                raise _TranslateError(message)
            yield from ((expanded, scope) for expanded in _expand_static_string(tokens))
            continue
        if tok == "#define":
            yield from ((expanded, scope) for expanded in _expand_define(tokens))
            continue

        yield tok, scope
        if tok.lower() in _OPERAND_TOKS:
            yield _read_operand(tokens, tok), scope
        if tok in (":", ";"):
            in_def = tok == ":"

    if in_def and scope.namespace:
        message = f"Незакрытое определение слова в {path}"
        raise _TranslateError(message)


def _lit(code: list[Instruction], val: int) -> None:
    code.append({"opcode": Opcode.LIT, "operand": val})


def _op(code: list[Instruction], op: Opcode, operand: int = 0) -> None:
    code.append({"opcode": op, "operand": operand})


_BYTES_PER_WORD = 4
_ADDRESS_LIMIT = MAX_IMAGE  # Адрес в JMP, JZ и CALL занимает 24 бита.


def _address_word(
    name: _Symbol, address: int, code: list[Instruction], words: dict[_Symbol, int], code_base: int
) -> None:
    words[name] = code_base + _wlen(code)
    _lit(code, address)
    _op(code, Opcode.RET)


class _TypedData:
    def __init__(self) -> None:
        self.types: dict[_Symbol, Layout] = {}
        self.objects: dict[_Symbol, tuple[Layout, int]] = {}

    def type_of(self, scope: _Scope, name: str) -> Layout | None:
        key = scope.resolve(name, self.types)
        return self.types[key] if key is not None else PRIMITIVES.get(name)

    @staticmethod
    def number(token: str, scope: _Scope, constants: dict[_Symbol, int]) -> int:
        key = scope.resolve(token, constants)
        if key is not None:
            return constants[key]
        literal = CHAR_PREFIX.match(token)
        if literal is not None:
            token, _ = read_character_literal(token, literal.end(), literal[1])
        try:
            return int(token, 0)
        except ValueError as exc:
            message = f"Ожидался константный размер или индекс: {token}"
            raise _TranslateError(message) from exc

    def declarator(self, name: str, layout: Layout, scope: _Scope, constants: dict[_Symbol, int]) -> tuple[str, Layout]:
        name, count = name_and_index(name)
        if count is not None:
            layout = array_layout(layout, self.number(count, scope, constants))
        return name, layout

    def structure(self, tokens: list[tuple[str, _Scope]], i: int, scope: _Scope, constants: dict[_Symbol, int]) -> int:
        name = _read_operand((tok for tok, _ in tokens[i : i + 1]), "struct")
        name, array = name_and_index(name)
        key = scope.qualify(name)
        if array is not None or key in self.types or name in PRIMITIVES:
            message = f"Недопустимое или повторное имя типа: {name}"
            raise _TranslateError(message)
        fields: list[tuple[str, Layout]] = []
        i += 1
        while i < len(tokens) and tokens[i][0] != "endstruct":
            type_name = tokens[i][0]
            layout = self.type_of(scope, type_name)
            if layout is None:
                message = f"Неизвестный тип поля {type_name} в {name}"
                raise _TranslateError(message)
            field = _read_operand((tok for tok, _ in tokens[i + 1 : i + 2]), type_name)
            fields.append(self.declarator(field, layout, scope, constants))
            i += 2
        if i >= len(tokens):
            message = f"Структура {name} не закрыта: ожидается endstruct"
            raise _TranslateError(message)
        self.types[key] = structure_layout(fields)
        return i + 1

    def reference(self, token: str, scope: _Scope, constants: dict[_Symbol, int], code: list[Instruction]) -> bool:
        parts = re.split(r"\.(?![^\[\]]*\])", token)

        def number(value: str) -> int:
            return self.number(value, scope, constants)

        for size in range(len(parts), 0, -1):
            prefix = re.fullmatch(r"([^\[\]]+)(?:\[([^\[\]]*)\])?", ".".join(parts[:size]))
            if prefix is None:
                continue
            base, subscript = prefix.groups()
            object_key = scope.resolve(base, self.objects)
            if object_key is not None:
                layout, address = self.objects[object_key]
                layout, displacement = indexed(layout, subscript, number)
                value, is_property = member(layout, parts[size:], number, on_type=False)
                _lit(code, value if is_property else address + displacement + value)
                return True
            if subscript is not None or size == len(parts):
                continue
            type_layout = self.type_of(scope, base)
            if type_layout is not None:
                self._emit_type_reference(type_layout, parts[size:], number, code)
                return True
        return False

    @staticmethod
    def _emit_type_reference(
        layout: Layout, parts: list[str], number: Callable[[str], int], code: list[Instruction]
    ) -> None:
        value, is_property = member(layout, parts, number, on_type=True)
        if is_property or value:
            _lit(code, value)
        if value and not is_property:
            _op(code, Opcode.ADD)


def _wlen(code: list[Instruction]) -> int:
    """Размер списка инструкций в байтах (каждая инструкция = 4 байта, LIT = 8 байт)."""
    return sum(8 if i["opcode"] == Opcode.LIT else 4 for i in code)


def _build_print_cstr(offset: int) -> tuple[list[Instruction], int]:
    """Скомпилировать print_cstr ( addr -- ).

    offset - абсолютный байтовый адрес первой инструкции.
    Возвращает (код, адрес_функции).

    Алгоритм: dup @ dup 0= if drop drop ret then emit addr+1 jmp loop.
    """
    code: list[Instruction] = []
    loop = offset + _wlen(code)
    _op(code, Opcode.DUP)
    _op(code, Opcode.LOAD)
    _op(code, Opcode.DUP)
    jz_idx = len(code)
    _op(code, Opcode.JZ, 0)
    _lit(code, _MMIO_OUT)
    _op(code, Opcode.STORE)
    _lit(code, 4)
    _op(code, Opcode.ADD)
    _op(code, Opcode.JMP, loop)
    exit_pc = offset + _wlen(code)
    code[jz_idx]["operand"] = exit_pc
    _op(code, Opcode.DROP)
    _op(code, Opcode.DROP)
    _op(code, Opcode.RET)
    return code, offset


def _build_print_num(offset: int) -> tuple[list[Instruction], int]:
    """Скомпилировать print_num ( n -- ).

    offset - абсолютный байтовый адрес первой инструкции.
    Выводит десятичное представление знакового числа.

    """
    code: list[Instruction] = []

    def w() -> int:
        return offset + _wlen(code)

    _op(code, Opcode.DUP)
    _lit(code, 0)
    _op(code, Opcode.EQ)
    jz_zero = len(code)
    _op(code, Opcode.JZ, 0)
    _op(code, Opcode.DROP)
    _lit(code, 48)
    _lit(code, _MMIO_OUT)
    _op(code, Opcode.STORE)
    _op(code, Opcode.RET)
    code[jz_zero]["operand"] = w()

    _op(code, Opcode.DUP)
    _lit(code, 0)
    _op(code, Opcode.LT)
    _op(code, Opcode.DUP)
    jz_neg = len(code)
    _op(code, Opcode.JZ, 0)
    _lit(code, 45)
    _lit(code, _MMIO_OUT)
    _op(code, Opcode.STORE)
    _op(code, Opcode.SWAP)
    _op(code, Opcode.INVERT)
    _lit(code, 1)
    _op(code, Opcode.ADD)
    _op(code, Opcode.SWAP)
    code[jz_neg]["operand"] = w()
    _op(code, Opcode.DROP)

    _lit(code, 0)
    _op(code, Opcode.SWAP)  # (n, counter) -> (counter, n): TOS=n, NOS=counter
    push_loop = w()
    # стек TOS=n, NOS=counter. Если n=0 -> выйти.
    _op(code, Opcode.DUP)
    jz_push = len(code)
    _op(code, Opcode.JZ, 0)  # JZ снимает дубль; если n=0 -> exit
    _op(code, Opcode.DUP)
    _lit(code, 10)
    _op(code, Opcode.MOD)
    _op(code, Opcode.TO_R)  # digit -> RS
    _lit(code, 10)
    _op(code, Opcode.DIV)  # n/10
    _op(code, Opcode.SWAP)
    _lit(code, 1)
    _op(code, Opcode.ADD)  # counter+1
    _op(code, Opcode.SWAP)
    _op(code, Opcode.JMP, push_loop)
    code[jz_push]["operand"] = w()
    _op(code, Opcode.DROP)  # drop n=0

    pop_loop = w()
    # стек: (counter). Если counter=0 -> завершить.
    _op(code, Opcode.DUP)
    jz_pop = len(code)
    _op(code, Opcode.JZ, 0)  # JZ снимает дубль; если 0 -> done
    _lit(code, 1)
    _op(code, Opcode.SUB)
    _op(code, Opcode.R_FROM)
    _lit(code, 48)
    _op(code, Opcode.ADD)
    _lit(code, _MMIO_OUT)
    _op(code, Opcode.STORE)
    _op(code, Opcode.JMP, pop_loop)
    code[jz_pop]["operand"] = w()
    _op(code, Opcode.DROP)
    _op(code, Opcode.RET)

    return code, offset


_BUILTINS: dict[str, Opcode] = {
    "+": Opcode.ADD,
    "-": Opcode.SUB,
    "*": Opcode.MUL,
    "/": Opcode.DIV,
    "mod": Opcode.MOD,
    "=": Opcode.EQ,
    "<": Opcode.LT,
    ">": Opcode.GT,
    "and": Opcode.AND,
    "or": Opcode.OR,
    "invert": Opcode.INVERT,
    "<<": Opcode.SHL,
    ">>": Opcode.SHR,
    "|>>": Opcode.SAR,
    "@": Opcode.LOAD,
    "!": Opcode.STORE,
    "dup": Opcode.DUP,
    "drop": Opcode.DROP,
    "swap": Opcode.SWAP,
    "over": Opcode.OVER,
    ">r": Opcode.TO_R,
    "r>": Opcode.R_FROM,
    "r@": Opcode.R_FETCH,
    "execute": Opcode.EXECUTE,
    "nop": Opcode.NOP,
    "set_ptbr": Opcode.SET_PTBR,
    "set_fault_vector": Opcode.SET_FAULT_VECTOR,
    "enter_user": Opcode.ENTER_USER,
    "fault_va": Opcode.FAULT_VA,
    "fault_access": Opcode.FAULT_ACCESS,
    "fault_cause": Opcode.FAULT_CAUSE,
    "fault_pc": Opcode.FAULT_PC,
    "trap_ret": Opcode.TRAP_RET,
    "trap_abort": Opcode.TRAP_ABORT,
    "set_syscall_page": Opcode.SET_SYSCALL_PAGE,
    "syscall": Opcode.SYSCALL,
    "sysret": Opcode.SYSRET,
    "tlb_flush": Opcode.TLB_FLUSH,
}


def _handle_string_token(
    tok: str,
    cur: list[Instruction],
    data_section: list[int],
    data_base: int,
    addr_print_cstr: int,
) -> None:
    is_dot = tok.startswith('." ')
    text = tok[3:-1]
    str_offset = len(data_section)
    for ch in text:
        data_section.append(ord(ch))
    data_section.append(0)
    _lit(cur, data_base + str_offset * _BYTES_PER_WORD)
    if is_dot:
        _op(cur, Opcode.CALL, addr_print_cstr)


def _handle_special(  # noqa: C901
    tok: str,
    tokens: list[tuple[str, _Scope]],
    idx: int,
    scope: _Scope,
    cur: list[Instruction],
    word_code: list[Instruction],
    word_dict: dict[_Symbol, int],
    const_dict: dict[_Symbol, int],
    ctrl: list[int],
    data_section: list[int],
    data_base: int,
    word_code_base: int,
    in_def: bool,
) -> tuple[int, bool, list[Instruction]]:
    """Обработать управляющие токены. Возвращает (новый_idx, новый_in_def, новый_cur)."""
    if tok == ":":
        name = tokens[idx][0]
        idx += 1
        word_dict[scope.qualify(name)] = word_code_base + _wlen(word_code)
        return idx, True, word_code

    if tok == ";":
        _op(cur, Opcode.RET)
        return idx, False, []  # cur будет заменён в caller на main_code

    if tok == "if":
        ctrl.append(len(cur))  # индекс if для обратной заплатки
        _op(cur, Opcode.JZ, 0)
        return idx, in_def, cur

    if tok == "else":
        jz_ii = ctrl.pop()
        ctrl.append(len(cur))  # индекс jmp для обратной заплатки
        _op(cur, Opcode.JMP, 0)
        cur[jz_ii]["operand"] = _wlen(cur)
        return idx, in_def, cur

    if tok == "then":
        ii = ctrl.pop()
        cur[ii]["operand"] = _wlen(cur)
        return idx, in_def, cur

    if tok == "begin":
        ctrl.append(_wlen(cur))  # таргет для джампа
        return idx, in_def, cur

    if tok == "until":
        _op(cur, Opcode.JZ, ctrl.pop())
        return idx, in_def, cur

    if tok == "again":
        _op(cur, Opcode.JMP, ctrl.pop())
        return idx, in_def, cur

    if tok == "while":
        ctrl.append(len(cur))  # заплатка для джз
        _op(cur, Opcode.JZ, 0)
        return idx, in_def, cur

    if tok == "repeat":
        jz_ii = ctrl.pop()  # индекс джз для обратной заплатки
        begin_w = ctrl.pop()  # начало таргета
        _op(cur, Opcode.JMP, begin_w)
        cur[jz_ii]["operand"] = _wlen(cur)  # джз таргет
        return idx, in_def, cur

    if tok == "variable":
        name = tokens[idx][0]
        idx += 1
        var_offset = len(data_section)
        data_section.append(0)
        _address_word(
            scope.qualify(name), data_base + var_offset * _BYTES_PER_WORD, word_code, word_dict, word_code_base
        )
        return idx, in_def, cur

    if tok == "allot":
        if not cur or cur[-1].get("opcode") != Opcode.LIT:
            raise _TranslateError(tok)
        n = cur[-1].get("operand", 0)
        cur.pop()
        for _ in range(n):
            data_section.append(0)
        return idx, in_def, cur

    if tok == "constant":
        name = tokens[idx][0]
        idx += 1
        if not cur or cur[-1].get("opcode") != Opcode.LIT:
            raise _TranslateError(name)
        val = cur[-1].get("operand", 0)
        cur.pop()
        const_dict[scope.qualify(name)] = val
        return idx, in_def, cur

    if tok == "'":
        name = tokens[idx][0]
        idx += 1
        key = scope.resolve(name, word_dict)
        if key is None and name in MEMORY_WORDS and (MEMORY_SCOPE, name) in word_dict:
            key = MEMORY_SCOPE, name
        if key is None:
            raise _TranslateError(name)
        _lit(cur, word_dict[key])
        return idx, in_def, cur

    if tok.upper() == "[CHAR]":
        ch = tokens[idx][0]
        idx += 1
        _lit(cur, ord(ch[0]))
        return idx, in_def, cur

    raise _TranslateError(tok)


_SHORTHAND: dict[str, tuple[int, Opcode]] = {
    "1+": (1, Opcode.ADD),
    "1-": (1, Opcode.SUB),
    "2*": (2, Opcode.MUL),
}


def _emit_io_word(tok: str, cur: list[Instruction], addr_print_num: int) -> bool:
    """I/O и прочие мета-слова. Возвращает True если обработано."""
    if tok == "emit":
        _lit(cur, _MMIO_OUT)
        _op(cur, Opcode.STORE)
    elif tok == "key":
        _lit(cur, _MMIO_IN)
        _op(cur, Opcode.LOAD)
    elif tok == "cr":
        _lit(cur, 10)
        _lit(cur, _MMIO_OUT)
        _op(cur, Opcode.STORE)
    elif tok == ".":
        _op(cur, Opcode.CALL, addr_print_num)
    elif tok == "halt":
        _op(cur, Opcode.HALT)
    elif tok == "exit":
        _op(cur, Opcode.RET)
    else:
        return False
    return True


_COMPOUND: dict[str, list[tuple[bool, Opcode | int]]] = {
    "0=": [(True, 0), (False, Opcode.EQ)],
    "<>": [(False, Opcode.EQ), (False, Opcode.INVERT)],
    "negate": [(False, Opcode.INVERT), (True, 1), (False, Opcode.ADD)],
    "nip": [(False, Opcode.SWAP), (False, Opcode.DROP)],
    "rot": [(False, Opcode.TO_R), (False, Opcode.SWAP), (False, Opcode.R_FROM), (False, Opcode.SWAP)],
    ">=": [(False, Opcode.LT), (False, Opcode.INVERT)],
    "<=": [(False, Opcode.GT), (False, Opcode.INVERT)],
    "2dup": [(False, Opcode.OVER), (False, Opcode.OVER)],
    "2drop": [(False, Opcode.DROP), (False, Opcode.DROP)],
    "cells": [(True, 4), (False, Opcode.MUL)],
    "chars": [(True, 4), (False, Opcode.MUL)],
    "cell+": [(True, 4), (False, Opcode.ADD)],
    "char+": [(True, 4), (False, Opcode.ADD)],
}


def _emit_builtin_word(tok: str, cur: list[Instruction], addr_print_num: int) -> bool:
    """Встроенные слова. Возвращает True если обработано."""
    if tok.lower() in _BUILTINS:
        _op(cur, _BUILTINS[tok.lower()])
        return True
    if tok in _SHORTHAND:
        val, opc = _SHORTHAND[tok]
        _lit(cur, val)
        _op(cur, opc)
        return True
    if tok in _COMPOUND:
        for is_lit, val in _COMPOUND[tok]:
            if is_lit:
                _lit(cur, val)
            else:
                _op(cur, val)  # type: ignore[arg-type]
        return True
    return _emit_io_word(tok, cur, addr_print_num)


_CONTROL_TOKS = frozenset(
    [
        ":",
        ";",
        "if",
        "else",
        "then",
        "begin",
        "until",
        "again",
        "while",
        "repeat",
        "variable",
        "allot",
        "constant",
        "'",
        "[char]",
        "[CHAR]",
    ]
)


def _compile_tokens(  # noqa: C901
    tokens: list[tuple[str, _Scope]],
    addr_print_cstr: int,
    addr_print_num: int,
    word_code_base: int,
    data_base: int,
) -> tuple[list[Instruction], list[Instruction], list[int], dict[_Symbol, int]]:
    """Однопроходный компилятор Forth.

    Возвращает (word_code, main_code, data_section, word_dict).
    Адреса JMP/JZ/CALL внутри main_code хранятся как индексы в main_code;
    layout() скорректирует их, добавив main_base.
    """
    word_code: list[Instruction] = []
    main_code: list[Instruction] = []
    data_section: list[int] = []
    word_dict: dict[_Symbol, int] = {}
    const_dict: dict[_Symbol, int] = {}
    typed = _TypedData()
    symbols = ChainMap(word_dict, const_dict)
    ctrl: list[int] = []
    in_def = False
    cur: list[Instruction] = main_code

    i = 0
    while i < len(tokens):
        tok, scope = tokens[i]
        i += 1

        if tok.startswith('." ') or tok.startswith('S" '):
            _handle_string_token(tok, cur, data_section, data_base, addr_print_cstr)
            continue

        if tok.lower() in _CONTROL_TOKS or tok in ("'", "[CHAR]", "[char]"):
            new_idx, new_in_def, new_cur = _handle_special(
                tok,
                tokens,
                i,
                scope,
                cur,
                word_code,
                word_dict,
                const_dict,
                ctrl,
                data_section,
                data_base,
                word_code_base,
                in_def,
            )
            i = new_idx
            if tok == ";" and not new_in_def:
                in_def = False
                cur = main_code
            elif tok == ":" and new_in_def:
                in_def = True
                cur = word_code
            else:
                in_def = new_in_def
                if new_cur is not word_code and new_cur is not main_code:
                    cur = main_code
                else:
                    cur = new_cur
            continue

        if _emit_builtin_word(tok, cur, addr_print_num):
            continue

        key = scope.resolve(tok, symbols)
        if key is not None:
            if key in typed.objects:
                _lit(cur, typed.objects[key][1])
            elif key in word_dict:
                _op(cur, Opcode.CALL, word_dict[key])
            else:
                _lit(cur, const_dict[key])
            continue

        if tok == "struct":
            if in_def:
                message = "struct допускается только вне определения слова"
                raise _TranslateError(message)
            i = typed.structure(tokens, i, scope, const_dict)
            continue

        layout = typed.type_of(scope, tok)
        if layout is not None and not in_def:
            declaration = _read_operand((item for item, _ in tokens[i : i + 1]), tok)
            name, layout = typed.declarator(declaration, layout, scope, const_dict)
            key = scope.qualify(name)
            if key in symbols:
                message = f"Повторное объявление объекта {name}"
                raise _TranslateError(message)
            address = data_base + len(data_section) * _BYTES_PER_WORD
            size = align_up(layout.size, _BYTES_PER_WORD)
            if address + size > _ADDRESS_LIMIT:
                message = f"Переполнение размера или адреса объекта {name}"
                raise _TranslateError(message)
            typed.objects[key] = layout, address
            data_section.extend([0] * (size // _BYTES_PER_WORD))
            _address_word(key, address, word_code, word_dict, word_code_base)
            i += 1
            continue

        if typed.reference(tok, scope, const_dict, cur):
            continue

        helper = word_dict.get((MEMORY_SCOPE, tok)) if tok in MEMORY_WORDS else None
        if helper is not None:
            _op(cur, Opcode.CALL, helper)
            continue

        try:
            _lit(cur, int(tok, 0))
            continue
        except ValueError:
            pass

        raise _TranslateError(tok)

    return word_code, main_code, data_section, word_dict


def _patch_cf(code: list[Instruction], base: int) -> None:
    """Исправить JMP/JZ с относительных индексов на абсолютные адреса."""
    cf = {Opcode.JMP, Opcode.JZ}
    for instr in code:
        if instr.get("opcode") in cf:
            instr["operand"] = base + instr.get("operand", 0)


def _layout(
    runtime: list[Instruction],
    word_code: list[Instruction],
    main_code: list[Instruction],
    data_section: list[int],
    word_base: int,
) -> list[Instruction]:
    main_base = word_base + _wlen(word_code)
    _patch_cf(word_code, word_base)
    _patch_cf(main_code, main_base)
    jmp: list[Instruction] = [{"opcode": Opcode.JMP, "operand": main_base}]
    if not main_code or main_code[-1].get("opcode") != Opcode.HALT:
        main_code.append({"opcode": Opcode.HALT, "operand": 0})
    data: list[Instruction] = [{"opcode": Opcode.NOP, "operand": w} for w in data_section]
    return jmp + runtime + word_code + main_code + data


def _resolve_origin(tokens: list[str], origin: int | None) -> tuple[list[str], int]:
    if tokens and tokens[0].lower() == "org":
        operand = _read_operand(iter(tokens[1:]), "org")
        try:
            source_origin = int(operand, 0)
        except ValueError as exc:
            message = f"org: ожидался байтовый адрес, получено {operand!r}"
            raise _TranslateError(message) from exc
        if origin is not None and origin != source_origin:
            message = "org: исходник и --org задают разные адреса"
            raise _TranslateError(message)
        origin = source_origin
        tokens = tokens[2:]

    if origin is None:
        origin = 0
    if not 0 <= origin < _ADDRESS_LIMIT or origin % _BYTES_PER_WORD:
        message = "org: нужен 24-битный адрес, кратный 4"
        raise _TranslateError(message)
    return tokens, origin


def translate(
    source: str,
    *,
    source_path: str | Path | None = None,
    symbols: dict[int, str] | None = None,
    origin: int | None = None,
) -> list[Instruction]:
    """Транслировать Forth-исходник в список инструкций.

    source_path задаёт путь к исходнику для разрешения относительных #include.
    origin или начальная директива org задаёт байтовый адрес загрузки.

    >>> instrs = translate("2 3 +")
    >>> from isa import Opcode
    >>> Opcode.ADD in [i["opcode"] for i in instrs]
    True

    >>> instrs2 = translate(": sq dup * ; 5 sq")
    >>> from isa import Opcode
    >>> Opcode.MUL in [i["opcode"] for i in instrs2]
    True
    """
    code, _ = _compile_source(source, source_path, symbols, origin)
    return code


def _compile_source(
    source: str,
    source_path: str | Path | None,
    symbols: dict[int, str] | None,
    origin: int | None,
) -> tuple[list[Instruction], int]:
    source_tokens, origin = _resolve_origin(tokenize(source), origin)
    path = Path(source_path).resolve() if source_path is not None else None
    stack = (path,) if path is not None else ()
    tokens = list(_scoped_tokens(iter(source_tokens), path, _Scope(), {}, stack))
    helper_scope = _Scope(MEMORY_SCOPE)
    tokens = [(tok, helper_scope) for tok in memory_helpers({tok for tok, _ in tokens})] + tokens

    runtime_base = origin + _BYTES_PER_WORD  # после ведущего JMP
    rt_cstr, addr_cstr = _build_print_cstr(runtime_base)
    rt_num, addr_num = _build_print_num(runtime_base + _wlen(rt_cstr))
    runtime = rt_cstr + rt_num
    word_code_base = runtime_base + _wlen(runtime)

    wc1, mc1, _, _ = _compile_tokens(tokens, addr_cstr, addr_num, word_code_base, 0)
    mc1_halt_extra = 0 if mc1 and mc1[-1].get("opcode") == Opcode.HALT else _BYTES_PER_WORD
    data_base = word_code_base + _wlen(wc1) + _wlen(mc1) + mc1_halt_extra

    wc, mc, ds, words = _compile_tokens(tokens, addr_cstr, addr_num, word_code_base, data_base)
    if data_base + _BYTES_PER_WORD * len(ds) > _ADDRESS_LIMIT:
        message = "org: программа выходит за пределы 24-битного адресного пространства"
        raise _TranslateError(message)
    if symbols is not None:
        symbols.update({addr_cstr: "print_cstr", addr_num: "print_num"})
        symbols.update(
            {
                address: name[1] if name[0] == MEMORY_SCOPE else ".".join(filter(None, name))
                for name, address in words.items()
            }
        )
    return _layout(runtime, wc, mc, ds, word_code_base), origin


def main() -> None:
    """Запуск транслятора из командной строки.

    Использование: translator.py <source.fth> <target.bin> [--org ADDRESS] [--debug] [--symbols]
    """
    parser = argparse.ArgumentParser(description="Compile Forth for the stack machine.")
    parser.add_argument("source", help="Forth source file")
    parser.add_argument("binary", help="output binary")
    parser.add_argument("--org", "--origin", type=lambda value: int(value, 0), help="byte address of the image")
    parser.add_argument("--debug", action="store_true", help="write the hexadecimal disassembly")
    parser.add_argument("--symbols", action="store_true", help="export word addresses")
    args = parser.parse_args()
    src_path, bin_path = args.source, args.binary

    with open(src_path, encoding="utf-8") as f:
        source = f.read()

    symbols: dict[int, str] | None = {} if args.symbols else None
    try:
        code, origin = _compile_source(source, src_path, symbols, args.org)
    except _TranslateError as exc:
        sys.exit(f"{src_path}: {exc}")
    binary = to_bytes(code)

    with open(bin_path, "wb") as f:
        f.write(binary)

    if symbols is not None:
        Path(f"{bin_path}.symbols.json").write_text(json.dumps(symbols, ensure_ascii=False), encoding="utf-8")

    if args.debug:
        hex_path = bin_path + ".hex"
        with open(hex_path, "w", encoding="utf-8") as f:
            f.write(to_hex(code, origin=origin))
        print(f"Wrote {hex_path}")

    loc = len([ln for ln in source.splitlines() if ln.strip()])
    print(f"source LoC: {loc} code instr: {len(code)}")


if __name__ == "__main__":
    main()
