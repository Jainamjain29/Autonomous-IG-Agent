"""Cryptographic helpers for securing API keys using Fernet symmetric encryption."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken


def find_dotenv_path() -> Path:
    """Find .env file in project root."""
    project_root = Path(__file__).resolve().parent.parent.parent
    return project_root / ".env"


def get_master_key(custom_key: Optional[str | bytes] = None) -> bytes:
    """Retrieve the Fernet master key from parameter, environment, or .env file."""
    if custom_key is not None:
        key_str = custom_key.decode("utf-8") if isinstance(custom_key, bytes) else custom_key
        return key_str.strip().encode("utf-8")

    key = os.getenv("SETTINGS_MASTER_KEY")
    if key and key.strip():
        return key.strip().encode("utf-8")

    # Fallback: check .env directly
    dotenv_path = find_dotenv_path()
    if dotenv_path.exists():
        try:
            with open(dotenv_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("SETTINGS_MASTER_KEY=") and not line.startswith("#"):
                        val = line.split("=", 1)[1].strip().strip("'\"")
                        if val:
                            return val.encode("utf-8")
        except Exception:
            pass

    raise ValueError("SETTINGS_MASTER_KEY is missing. Run 'python -m core.settings.init_key' to generate one.")


def encrypt(plaintext: str, master_key: Optional[str | bytes] = None) -> str:
    """Encrypt a plaintext string using Fernet and return the ciphertext as string."""
    key = get_master_key(master_key)
    f = Fernet(key)
    encrypted_bytes = f.encrypt(plaintext.encode("utf-8"))
    return encrypted_bytes.decode("utf-8")


def decrypt(ciphertext: str | bytes, master_key: Optional[str | bytes] = None) -> str:
    """Decrypt a ciphertext string or bytes using Fernet.
    
    Raises:
        ValueError: If the key is invalid or ciphertext is corrupted.
    """
    key = get_master_key(master_key)
    f = Fernet(key)
    data = ciphertext.encode("utf-8") if isinstance(ciphertext, str) else ciphertext
    try:
        decrypted_bytes = f.decrypt(data)
        return decrypted_bytes.decode("utf-8")
    except InvalidToken as exc:
        raise ValueError("Decryption failed: invalid SETTINGS_MASTER_KEY or corrupted ciphertext") from exc
