"""Compile-time literals and layouts for the CSA Forth extensions."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass


class _TranslateError(Exception):
    """Ошибка трансляции Forth-программы."""


CHAR_PREFIX = re.compile(r"(c[0-9]*|u)'")
ARRAY_NAME = re.compile(r"([^\s.\[\]]+)(?:\[([^\[\]]*)\])?")
MAX_IMAGE = 1 << 24
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", "0": "\0", "\\": "\\", "'": "'", '"': '"'}


def _literal_end(source: str, start: int) -> int:
    i = start
    while i < len(source) and source[i] not in "\r\n":
        if source[i] == "'":
            return i
        i += 2 if source[i] == "\\" else 1
    message = "Незакрытый символьный литерал"
    raise _TranslateError(message)


def _literal_chars(body: str) -> Iterator[tuple[str, bool]]:
    i = 0
    while i < len(body):
        ch = body[i]
        i += 1
        if ch != "\\":
            yield ch, False
            continue
        if i >= len(body):
            message = "Незавершённая escape-последовательность"
            raise _TranslateError(message)
        escape = body[i]
        i += 1
        if escape == "x":
            digits = body[i : i + 2]
            if not re.fullmatch(r"[0-9a-fA-F]{2}", digits):
                message = r"После \x ожидаются две шестнадцатеричные цифры"
                raise _TranslateError(message)
            yield chr(int(digits, 16)), True
            i += 2
        elif escape in _ESCAPES:
            yield _ESCAPES[escape], False
        else:
            message = f"Неизвестная escape-последовательность: \\{escape}"
            raise _TranslateError(message)


def _pack_utf8(chars: list[tuple[str, bool]], prefix: str) -> int:
    if prefix not in ("c", "c1", "c2", "c3", "c4"):
        message = "Допустимая ширина символьного литерала: c1-c4"
        raise _TranslateError(message)
    try:
        packed = b"".join(bytes((ord(ch),)) if raw else ch.encode("utf-8") for ch, raw in chars)
    except UnicodeEncodeError as exc:
        message = "Недопустимый символ Unicode в литерале UTF-8"
        raise _TranslateError(message) from exc
    if not 1 <= len(packed) <= 4:
        message = "Символьный литерал должен занимать от 1 до 4 байт UTF-8"
        raise _TranslateError(message)
    if prefix != "c" and len(packed) != int(prefix[1]):
        message = f"Литерал {prefix} должен содержать {prefix[1]} байт, получено {len(packed)}"
        raise _TranslateError(message)
    return int.from_bytes(packed, "big")


def read_character_literal(source: str, body_start: int, prefix: str) -> tuple[str, int]:
    end = _literal_end(source, body_start)
    if end + 1 < len(source) and not source[end + 1].isspace():
        message = "После символьного литерала ожидается пробел"
        raise _TranslateError(message)
    chars = list(_literal_chars(source[body_start:end]))
    if prefix == "u":
        if len(chars) != 1 or 0xD800 <= ord(chars[0][0]) <= 0xDFFF:
            message = "Литерал u должен содержать одну допустимую кодовую точку Unicode"
            raise _TranslateError(message)
        return str(ord(chars[0][0])), end + 1
    return str(_pack_utf8(chars, prefix)), end + 1


@dataclass(frozen=True)
class Layout:
    size: int
    align: int
    fields: dict[str, tuple[int, Layout]] | None = None
    element: Layout | None = None
    count: int | None = None


PRIMITIVES = {name: Layout(size, size) for name, size in (("byte", 1), ("half", 2), ("cell", 4))}


def align_up(value: int, alignment: int) -> int:
    return (value + alignment - 1) & -alignment


def array_layout(element: Layout, count: int) -> Layout:
    if count <= 0:
        message = "Размер массива должен быть положительным"
        raise _TranslateError(message)
    if count > MAX_IMAGE // element.size:
        message = "Переполнение размера массива"
        raise _TranslateError(message)
    return Layout(element.size * count, element.align, element=element, count=count)


def structure_layout(fields: list[tuple[str, Layout]]) -> Layout:
    if not fields:
        message = "Структура должна содержать хотя бы одно поле"
        raise _TranslateError(message)
    alignment = max(field.align for _, field in fields)
    offsets: dict[str, tuple[int, Layout]] = {}
    size = 0
    for name, field in fields:
        if name in offsets:
            message = f"Повторное объявление поля {name}"
            raise _TranslateError(message)
        offset = align_up(size, field.align)
        offsets[name] = offset, field
        size = offset + field.size
        if size > MAX_IMAGE:
            message = "Переполнение размера структуры"
            raise _TranslateError(message)
    return Layout(align_up(size, alignment), alignment, fields=offsets)


def name_and_index(token: str) -> tuple[str, str | None]:
    match = ARRAY_NAME.fullmatch(token)
    if match is None:
        message = f"Недопустимое имя или индекс: {token}"
        raise _TranslateError(message)
    return match[1], match[2]


def indexed(layout: Layout, index: str | None, number: Callable[[str], int]) -> tuple[Layout, int]:
    if index is None:
        return layout, 0
    if layout.element is None or layout.count is None:
        message = "Индекс допустим только для массива"
        raise _TranslateError(message)
    value = number(index)
    if not 0 <= value < layout.count:
        message = f"Индекс {value} за границами массива из {layout.count} элементов"
        raise _TranslateError(message)
    return layout.element, value * layout.element.size


def _property(layout: Layout, name: str, *, type_root: bool) -> int | None:
    if not type_root and name in (layout.fields or {}):
        return None
    return {"size": layout.size, "align": layout.align, "count": layout.count}.get(name)


def member(layout: Layout, parts: list[str], number: Callable[[str], int], *, on_type: bool) -> tuple[int, bool]:
    """Return displacement or a compile-time property."""
    offset = 0
    for i, part in enumerate(parts):
        if i == len(parts) - 1:
            if on_type and part == "offset" and i:
                return offset, True
            value = _property(layout, part, type_root=on_type and i == 0)
            if value is not None:
                return value, True
        name, index = name_and_index(part)
        fields = layout.fields or {}
        if name not in fields:
            message = f"Неизвестное поле {name}"
            raise _TranslateError(message)
        field_offset, field = fields[name]
        layout, index_offset = indexed(field, index, number)
        offset += field_offset + index_offset
    return offset, False


MEMORY_SCOPE = "\0memory"
_MEMORY_HELPERS = {
    "_ram_address": ("dup 4 >> 0x0FFFFFFF = if halt then", ()),
    "_byte_slot": (
        "_ram_address dup 0xFFFFFFFC and swap 3 and 3 swap - 8 *",
        ("_ram_address",),
    ),
    "_half_slot": ("dup 1 and if halt then _byte_slot 8 -", ("_byte_slot",)),
    "_fetch_bits": (">r swap @ swap >> r> and", ()),
    # Keep the mask on R while placing the new bits and building the mask for the old word.
    "_store_bits": (">r rot r@ and over << swap r> swap << invert rot dup >r @ and or r> !", ()),
    "c@": ("_byte_slot 0xFF _fetch_bits", ("_byte_slot", "_fetch_bits")),
    "c!": ("_byte_slot 0xFF _store_bits", ("_byte_slot", "_store_bits")),
    "w@": ("_half_slot 0xFFFF _fetch_bits", ("_half_slot", "_fetch_bits")),
    "w!": ("_half_slot 0xFFFF _store_bits", ("_half_slot", "_store_bits")),
    "c+!": ("dup >r c@ + r> c!", ("c@", "c!")),
    "c-!": ("dup >r c@ swap - r> c!", ("c@", "c!")),
    "+!": ("_ram_address dup >r @ + r> !", ("_ram_address",)),
    "-!": ("_ram_address dup >r @ swap - r> !", ("_ram_address",)),
}
MEMORY_WORDS = frozenset(("c@", "c!", "w@", "w!", "c+!", "c-!", "+!", "-!"))


def memory_helpers(words: set[str]) -> Iterator[str]:
    generated: set[str] = set()

    def emit(name: str) -> Iterator[str]:
        if name not in generated:
            generated.add(name)
            body, dependencies = _MEMORY_HELPERS[name]
            for dependency in dependencies:
                yield from emit(dependency)
            yield from (":", name, *body.split(), ";")

    for word in sorted(words & MEMORY_WORDS):
        yield from emit(word)
