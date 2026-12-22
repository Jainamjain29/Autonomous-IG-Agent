"""CLI tool to initialize SETTINGS_MASTER_KEY in .env."""
from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet


def init_key(env_path: Path | str | None = None) -> None:
    if env_path is not None:
        target_path = Path(env_path)
    else:
        project_root = Path(__file__).resolve().parent.parent.parent
        target_path = project_root / ".env"

    has_key = False
    if target_path.exists():
        with open(target_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith("SETTINGS_MASTER_KEY=") and not stripped.startswith("#"):
                    val = stripped.split("=", 1)[1].strip().strip("'\"")
                    if val:
                        has_key = True
                        break

    if has_key:
        print("already set")
        return

    new_key = Fernet.generate_key().decode("utf-8")

    # Append to .env (creating if missing), NEVER overwrite
    with open(target_path, "a", encoding="utf-8") as f:
        # Ensure starts on a new line
        f.write(f"\nSETTINGS_MASTER_KEY={new_key}\n")

    print("SETTINGS_MASTER_KEY added")


if __name__ == "__main__":
    init_key()
