from pathlib import Path

import pytest

from cache import MMIO_OUT_PORT
from isa import Instruction, Opcode, to_bytes, to_hex
from machine import simulation
from translator import _TranslateError, translate


def _run(source: str, path: Path) -> str:
    output, _, _ = simulation(translate(source, source_path=path), [])
    return "".join(map(chr, output))


@pytest.mark.parametrize(
    ("literal", "value"),
    [
        ("c'H'", 0x48),
        ("c' ('", 0x2028),
        ("c1'A'", 0x41),
        ("c2'12'", 0x3132),
        ("c3'123'", 0x313233),
        ("c4'1234'", 0x31323334),
        (r"c4'>> \0'", 0x3E3E2000),
        (r"c4'\n\r\t\0'", 0x0A0D0900),
        (r"""c4'\\\'\"\xFF'""", 0x5C2722FF),
        ("c'Б'", 0xD091),
        ("c4'АБ'", 0xD090D091),
        ("c'😀'", 0xF09F9880),
        ("u'Б'", 0x411),
        ("u'😀'", 0x1F600),
    ],
)
def test_character_literal_is_an_integer(literal: str, value: int) -> None:
    assert to_bytes(translate(literal)) == to_bytes(translate(hex(value)))


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("c''", "от 1 до 4"),
        ("c'abcde'", "от 1 до 4"),
        ("c1'Б'", "получено 2"),
        ("c5'a'", "ширина"),
        ("c'A", "Незакрытый"),
        ("c'A'junk", "пробел"),
        (r"c'\v'", "Неизвестная escape"),
        (r"c'\xF'", "две шестнадцатеричные"),
        ("u''", "одну допустимую"),
        ("u'АБ'", "одну допустимую"),
        ("u'\ud800'", "одну допустимую"),
        ("c'\ud800'", "Недопустимый символ"),
    ],
)
def test_invalid_character_literal(source: str, message: str) -> None:
    with pytest.raises(_TranslateError, match=message):
        translate(source)


def test_character_literals_in_defines_and_packed_output() -> None:
    source = r"""
    #include "os/io.fth"
    #define START c4'Hell'
    #define LETTER u'Я'
    : greet START io.print_packed c3'o!\n' io.print_packed ;
    greet c'Б' io.print_packed LETTER emit
    """
    assert _run(source, Path(__file__).with_name("main.fth")) == "Hello!\nБЯ"


def test_byte_memory_order_and_writes_preserve_neighbors(tmp_path: Path) -> None:
    source = """
    cell data
    0x11223344 data !
    data c@ . cr data 1 + c@ . cr data 2 + c@ . cr data 3 + c@ . cr
    0x1AA data c! data @ . cr
    0xBB data 1 + c! data @ . cr
    0xCC data 2 + c! data @ . cr
    0xDD data 3 + c! data @ .
    """
    assert _run(source, tmp_path / "main.fth").split() == [
        str(value) for value in (0x11, 0x22, 0x33, 0x44, -0x55DDCCBC, -0x5544CCBC, -0x554433BC, -0x55443323)
    ]


def test_halfwords_and_memory_arithmetic(tmp_path: Path) -> None:
    source = """
    cell data
    0x12345678 data !
    data w@ . cr data 2 + w@ . cr
    0x12345 data 2 + w! data @ . cr
    0xABCD data w! data w@ . cr
    0xAA00FF11 data !
    2 data 2 + c+! data 2 + c@ . cr
    3 data 2 + c-! data 2 + c@ . cr
    0x10 data +! data 3 + c@ . cr
    1 data -! data 3 + c@ .
    """
    assert _run(source, tmp_path / "main.fth").split() == [
        str(value) for value in (0x1234, 0x5678, 0x12342345, 0xABCD, 1, 254, 0x21, 0x20)
    ]


@pytest.mark.parametrize(
    "operation",
    ["data 1 + w@", "1 data 1 + w!", "0xFFFFFFF2 c@", "65 0xFFFFFFF2 c!", "65 0xFFFFFFF2 +!"],
)
def test_unaligned_halfwords_and_mmio_stop_before_access(tmp_path: Path, operation: str) -> None:
    source = f"cell data 88 emit {operation} 89 emit"
    assert _run(source, tmp_path / "main.fth") == "X"


def test_arrays_alignment_nested_fields_and_dynamic_pointers(tmp_path: Path) -> None:
    source = """
    #define CAPACITY 32
    struct context
        byte state
        half flags
        cell pc
        byte tail
    endstruct
    struct process
        cell pid
        cell ptbr
        byte state
        byte priority
        byte flags
        byte reserved
        byte name[CAPACITY]
    endstruct
    struct task
        half tag
        context registers[2]
    endstruct
    process processes[16]
    task tasks[2]
    byte buf[256]
    half values[0x10]
    cell numbers[32]
    : get_pc task.registers[1].pc @ ;
    41 processes[0].pid ! 42 processes[1].pid !
    0x1000 tasks[1].registers[1].pc !
    c'P' processes[0].name[0] c!
    77 numbers[5] ! 513 values[3] w! c'!' buf[255] c!
    context.size . cr context.align . cr context.flags.offset . cr
    process.size . cr process.name.offset . cr processes[0].name.count . cr
    task.size . cr task.registers[1].pc.offset . cr
    buf.size . cr buf.count . cr values.size . cr numbers.size . cr
    processes[0].pid @ . cr processes[1].pid @ . cr tasks[1] get_pc . cr
    c'P' processes[0].name[0] c@ = if 1 else 0 then . cr
    numbers[5] @ . cr values[3] w@ . cr buf[255] c@ .
    """
    assert _run(source, tmp_path / "main.fth").split() == [
        str(value) for value in (12, 4, 2, 44, 12, 32, 28, 20, 256, 256, 32, 128, 41, 42, 0x1000, 1, 77, 513, 33)
    ]


def test_static_field_and_index_use_one_literal() -> None:
    code = translate("struct record byte tag cell number endstruct record records[2] records[1].number")
    main_addr = code[0]["operand"]
    addr = 0
    for i, instruction in enumerate(code):
        if addr == main_addr:
            break
        addr += 8 if instruction["opcode"] == Opcode.LIT else 4
    assert code[i] == {"opcode": Opcode.LIT, "operand": main_addr + 12 + 8 + 4}
    assert code[i + 1]["opcode"] == Opcode.HALT


def test_typed_data_shares_existing_namespaces(tmp_path: Path) -> None:
    (tmp_path / "types.fth").write_text(
        "struct pair byte tag cell value endstruct pair record : item.with.dot 9 ;",
        encoding="utf-8",
    )
    (tmp_path / "io.fth").write_text(": init 7 ;", encoding="utf-8")
    source = """
    #include types.fth
    #include io.fth
    types.pair local
    42 types.record.value !
    : read-value types.pair.value @ ;
    types.record read-value . cr
    io.init . cr types.item.with.dot . cr
    usenamespace types
    10 local.value ! local pair.value @ . cr
    record.value @ .
    """
    assert _run(source, tmp_path / "main.fth").split() == ["42", "7", "9", "10", "42"]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("struct thing missing field endstruct", "Неизвестный тип"),
        ("struct thing cell a byte a endstruct", "Повторное объявление поля a"),
        ("struct thing cell a endstruct thing item item.b", "Неизвестное поле b"),
        ("struct thing cell a", "endstruct"),
        ("cell arr[0]", "положительным"),
        ("cell arr[-1]", "положительным"),
        ("cell arr[0x800000]", "Переполнение размера"),
        ("cell arr[2] arr[2]", "за границами"),
        ("cell arr[2] arr[-1]", "за границами"),
        ("cell arr[2] arr[i]", "константный размер или индекс"),
        ("cell scalar scalar[0]", "только для массива"),
    ],
)
def test_invalid_typed_data(source: str, message: str) -> None:
    with pytest.raises(_TranslateError, match=message):
        translate(source)


def test_define_emits_numeric_literals() -> None:
    source = "#define step -3 #define mask 0x10 : sum step mask + ; sum step +"
    assert translate(source) == translate(": sum -3 0x10 + ; sum -3 +")


def test_define_in_namespace(tmp_path: Path) -> None:
    (tmp_path / "config.fth").write_text("#define limit 42", encoding="utf-8")
    source = "#include config.fth config.limit . usenamespace config limit ."
    assert _run(source, tmp_path / "main.fth") == "4242"


def test_define_requires_number() -> None:
    with pytest.raises(_TranslateError, match="#define limit"):
        translate("#define limit nope")


@pytest.mark.parametrize("value", ["", "hi", "  hello (world)  "])
def test_static_string_matches_variable_initialization(value: str) -> None:
    source = f'static_string greeting "{value}" greeting @'
    expanded = f'variable greeting S" {value}" greeting ! greeting @'
    assert translate(source) == translate(expanded)


def test_static_string_in_namespace(tmp_path: Path) -> None:
    (tmp_path / "strings.fth").write_text('static_string greeting "Hello world"', encoding="utf-8")
    source = "#include strings.fth strings.greeting @ begin dup @ while dup @ emit cell+ repeat drop"
    assert _run(source, tmp_path / "main.fth") == "Hello world"


def test_include_with_namespaced_words_and_data(tmp_path: Path) -> None:
    library = tmp_path / "my libraries"
    library.mkdir()
    (library / "test.fth").write_text(
        '7 constant size variable state size state ! : suffix ." !" ; : hello state @ . suffix ;',
        encoding="utf-8",
    )
    source = '#include "my libraries/test.fth" test.hello usenamespace test hello'
    source += " ' test.hello execute ' hello execute test.size . test.state @ ."

    assert _run(source, tmp_path / "main.fth") == "7!7!7!7!77"


def test_nested_include_runs_once_and_keeps_namespace_local(tmp_path: Path) -> None:
    library = tmp_path / "lib"
    library.mkdir()
    (library / "base.fth").write_text('." init" : value 1 . ;', encoding="utf-8")
    (library / "feature.fth").write_text(
        "#include base.fth usenamespace base : run value ;",
        encoding="utf-8",
    )
    root = tmp_path / "main.fth"
    source = "#include lib/feature.fth #include lib/./base.fth feature.run"

    assert _run(source, root) == "init1"
    with pytest.raises(_TranslateError, match=r"^value$"):
        translate(f"{source} value", source_path=root)


def test_ambiguous_word_needs_namespace(tmp_path: Path) -> None:
    (tmp_path / "first.fth").write_text(": hello 1 . ;", encoding="utf-8")
    (tmp_path / "second.fth").write_text(": hello 2 . ;", encoding="utf-8")
    root = tmp_path / "main.fth"
    source = "#include first.fth #include second.fth usenamespace first usenamespace second"

    assert _run(f"{source} first.hello second.hello : hello 3 . ; hello", root) == "123"
    with pytest.raises(_TranslateError, match=r"first\.hello, second\.hello"):
        translate(f"{source} hello", source_path=root)


def test_include_cycle_is_reported(tmp_path: Path) -> None:
    (tmp_path / "test.fth").write_text("#include main.fth", encoding="utf-8")

    with pytest.raises(_TranslateError, match=r"main\.fth -> test\.fth -> main\.fth"):
        translate("#include test.fth", source_path=tmp_path / "main.fth")


@pytest.mark.parametrize("origin", [0x2000, 0x6000])
def test_org_runs_from_declared_address_and_returns(origin: int) -> None:
    source = """
    variable count
    static_string tag "X"
    : print-tag tag @ @ emit ;
    : action
      begin count @ dup 0 > while
        . count @ 1 - count !
      repeat drop
    ;
    2 count !
    ' print-tag execute
    action
    count @ if ." bad" else ." ok" then
    exit
    """
    symbols: dict[int, str] = {}
    code = translate(f"( load address ) org {origin:#x}\n{source}", symbols=symbols)
    unbased = translate(source)
    assert code == translate(source, origin=origin)
    assert len(to_bytes(code)) == len(to_bytes(unbased))
    assert code[0]["operand"] == origin + unbased[0]["operand"]
    assert symbols[origin + 4] == "print_cstr"
    assert to_hex(code, origin=origin).startswith(f"{origin}  -")

    boot: list[Instruction] = [
        {"opcode": Opcode.LIT, "operand": origin},
        {"opcode": Opcode.EXECUTE},
        {"opcode": Opcode.LIT, "operand": ord("!")},
        {"opcode": Opcode.LIT, "operand": MMIO_OUT_PORT},
        {"opcode": Opcode.STORE},
        {"opcode": Opcode.HALT},
    ]
    padding: list[Instruction] = [{"opcode": Opcode.NOP}] * ((origin - len(to_bytes(boot))) // 4)
    output, _, _ = simulation(boot + padding + code, [])
    assert "".join(map(chr, output)) == "X21ok!"


@pytest.mark.parametrize("origin", [-4, 3, 0xFFFFFC, 0x1000000])
def test_org_rejects_addresses_that_cannot_encode_the_image(origin: int) -> None:
    with pytest.raises(_TranslateError, match="org:"):
        translate("42 .", origin=origin)


def test_org_rejects_conflicting_addresses() -> None:
    with pytest.raises(_TranslateError, match="--org"):
        translate("org 0x2000 42 .", origin=0x4000)
