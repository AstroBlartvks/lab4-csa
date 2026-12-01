from pathlib import Path

import pytest

from isa import Instruction, Opcode, to_bytes, to_hex
from machine import MMIO_OUT_PORT, simulation
from translator import _TranslateError, translate


def _run(source: str, path: Path) -> str:
    output, _, _ = simulation(translate(source, source_path=path), [])
    return "".join(map(chr, output))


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
