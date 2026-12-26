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
import re
import subprocess
import sys
from functools import cache
from typing import Optional

from .logger import logger

LINUX_MACHINE_ID_PATHS = ("/etc/machine-id", "/var/lib/dbus/machine-id")


def _read_machine_id() -> Optional[str]:
    """The ID the operating system gives this computer at install time."""
    if sys.platform == "win32":
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography"
        ) as key:
            return str(winreg.QueryValueEx(key, "MachineGuid")[0]).strip() or None

    if sys.platform == "darwin":
        out = subprocess.run(
            ["ioreg", "-rd1", "-c", "IOPlatformExpertDevice"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout
        match = re.search(r'"IOPlatformUUID" = "([^"]+)"', out)
        return match.group(1) if match else None

    for path in LINUX_MACHINE_ID_PATHS:
        try:
            with open(path, encoding="utf-8") as f:
                machine_id = f.read().strip()
        except OSError:
            continue
        if machine_id:
            return machine_id
    return None


@cache
def get_machine_id_hash() -> Optional[str]:
    """A SHA-256 hash of this computer's OS machine ID, so the raw ID never
    leaves the computer. None when the OS doesn't give one."""
    try:
        machine_id = _read_machine_id()
    except Exception as e:
        logger.warning(f"Couldn't read the machine ID: {e}")
        return None
    if not machine_id:
        return None
    return hashlib.sha256(f"smart-notes-machine:{machine_id}".encode()).hexdigest()
