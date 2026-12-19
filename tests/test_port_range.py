"""Wave 4B: --port is range-checked up front (0..65535) instead of failing at bind with OverflowError."""

from __future__ import annotations

import importlib

import pytest

CASES = [('forgereceipts.cli', ['ui']), ('godlock.cli', ['serve']), ('miragegrid.cli', ['ui']), ('miragegrid.cli', ['serve']), ('staticclock.cli', ['ui']), ('staticclock.cli', ['serve']), ('vibelock.cli', ['ui']), ('vibelock.cli', ['serve'])]


def _module(name):
    if name == "vibelock.cli":
        # The bundled VibeLock engine needs its optional numeric deps (numpy, scipy).
        pytest.importorskip("numpy")
        pytest.importorskip("scipy")
    return importlib.import_module(name)


def _run(main, argv, capsys):
    try:
        rc = main(list(argv))
    except SystemExit as exc:
        rc = exc.code
    captured = capsys.readouterr()
    return rc, captured.out + captured.err


@pytest.mark.parametrize("module,argv", CASES)
@pytest.mark.parametrize("bad", ["-1", "70000", "65536"])
def test_out_of_range_port_rejected_before_bind(module, argv, bad, capsys):
    main = _module(module).main
    rc, text = _run(main, [*argv, "--port", bad], capsys)
    assert rc not in (0, None), text
    assert "0 to 65535" in text, text
    assert "OverflowError" not in text
    assert "Traceback" not in text


@pytest.mark.parametrize("module,argv", CASES)
@pytest.mark.parametrize("bad", ["-1", "70000"])
def test_out_of_range_port_equals_form_rejected(module, argv, bad, capsys):
    main = _module(module).main
    rc, text = _run(main, [*argv, f"--port={bad}"], capsys)
    assert rc not in (0, None), text
    assert "0 to 65535" in text, text
    assert "OverflowError" not in text


@pytest.mark.parametrize("module", sorted({m for m, _ in CASES}))
@pytest.mark.parametrize(
    "value,expected",
    [("0", 0), ("1", 1), ("8080", 8080), ("65535", 65535)],
)
def test_valid_ports_accepted(module, value, expected):
    assert _module(module).port_number(value) == expected


@pytest.mark.parametrize("module", sorted({m for m, _ in CASES}))
@pytest.mark.parametrize("value", ["-1", "65536", "70000", "abc", ""])
def test_port_number_rejects_invalid_values(module, value):
    import argparse

    with pytest.raises(argparse.ArgumentTypeError):
        _module(module).port_number(value)
