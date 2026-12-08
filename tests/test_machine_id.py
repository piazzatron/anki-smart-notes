"""
Copyright (C) 2024 Michael Piazza

This file is part of Smart Notes.

Smart Notes is free software: you can redistribute it and/or modify
it under the terms of the GNU General Public License as published by
the Free Software Foundation, either version 3 of the License, or
(at your option) any later version.

Smart Notes is distributed in the hope that it will be useful,
but WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
GNU General Public License for more details.

You should have received a copy of the GNU General Public License
along with Smart Notes.  If not, see <https://www.gnu.org/licenses/>.
"""

import hashlib
import subprocess
import sys
import types
from pathlib import Path
from typing import Any, Optional

import pytest

from src import machine_id

MACHINE_ID = "4C4C4544-0042-3510-8052-B4C04F4E3732"
EXPECTED_HASH = hashlib.sha256(f"smart-notes-machine:{MACHINE_ID}".encode()).hexdigest()

IOREG_OUTPUT = f"""+-o MacBookPro18,3  <class IOPlatformExpertDevice, id 0x100000110>
    {{
      "IOPlatformSerialNumber" = "C02XXXXXXX"
      "IOPlatformUUID" = "{MACHINE_ID}"
      "model" = <"MacBookPro18,3">
    }}
"""


@pytest.fixture(autouse=True)
def clear_cache() -> None:
    machine_id.get_machine_id_hash.cache_clear()


def _set_os(monkeypatch: pytest.MonkeyPatch, system: str) -> None:
    monkeypatch.setattr(machine_id.sys, "platform", system)


def test_macos_reads_the_platform_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_os(monkeypatch, "darwin")
    monkeypatch.setattr(
        machine_id.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=IOREG_OUTPUT),
    )

    assert machine_id.get_machine_id_hash() == EXPECTED_HASH


def test_windows_reads_the_machine_guid(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_os(monkeypatch, "win32")
    reads: list[tuple[Any, str]] = []

    class Key:
        def __enter__(self) -> "Key":
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def query(key: Key, name: str) -> tuple[str, int]:
        reads.append((key, name))
        return (MACHINE_ID, 1)

    winreg = types.SimpleNamespace(
        HKEY_LOCAL_MACHINE=object(),
        OpenKey=lambda root, path: Key(),
        QueryValueEx=query,
    )
    monkeypatch.setitem(sys.modules, "winreg", winreg)

    assert machine_id.get_machine_id_hash() == EXPECTED_HASH
    assert reads[0][1] == "MachineGuid"


@pytest.mark.parametrize(
    "etc_contents, dbus_contents, expected",
    [
        (f"{MACHINE_ID}\n", None, EXPECTED_HASH),
        (None, f"{MACHINE_ID}\n", EXPECTED_HASH),
        ("", None, None),
        (None, None, None),
    ],
)
def test_linux_reads_machine_id_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    etc_contents: Optional[str],
    dbus_contents: Optional[str],
    expected: Optional[str],
) -> None:
    _set_os(monkeypatch, "linux")
    paths = []
    for name, contents in (("etc", etc_contents), ("dbus", dbus_contents)):
        path = tmp_path / name
        if contents is not None:
            path.write_text(contents)
        paths.append(str(path))
    monkeypatch.setattr(machine_id, "LINUX_MACHINE_ID_PATHS", tuple(paths))

    assert machine_id.get_machine_id_hash() == expected


def test_a_failed_read_gives_no_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_os(monkeypatch, "darwin")

    def fail(*args: object, **kwargs: object) -> None:
        raise FileNotFoundError("ioreg")

    monkeypatch.setattr(machine_id.subprocess, "run", fail)

    assert machine_id.get_machine_id_hash() is None
