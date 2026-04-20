#!/usr/bin/env python3
"""Encrypt/decrypt the persisted SQLite database for GitHub Actions."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path


def usage() -> None:
    print(
        "Usage: db_crypto.py decrypt <input.enc> <output.db> | "
        "encrypt <input.db> <output.enc>",
        file=sys.stderr,
    )


def openssl(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        ["openssl", "enc", "-aes-256-cbc", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def decrypt(input_path: Path, output_path: Path) -> int:
    if not os.environ.get("DB_KEY"):
        print("::error::DB_KEY is not configured.", file=sys.stderr)
        return 2

    tmp_path = output_path.with_name(f"{output_path.name}.tmp")
    tmp_path.unlink(missing_ok=True)

    for env_name, label in (
        ("DB_KEY", "stable key"),
        ("LEGACY_DB_KEY", "legacy key"),
    ):
        if not os.environ.get(env_name):
            continue
        result = openssl(
            [
                "-d",
                "-pbkdf2",
                "-in",
                str(input_path),
                "-out",
                str(tmp_path),
                "-pass",
                f"env:{env_name}",
            ]
        )
        if result.returncode == 0:
            tmp_path.replace(output_path)
            print(f"Database decrypted with {label}.")
            if env_name == "LEGACY_DB_KEY":
                print(
                    "Database will be re-encrypted with the stable key on deploy."
                )
            return 0
        tmp_path.unlink(missing_ok=True)

    output_path.unlink(missing_ok=True)
    print(
        "::error::Failed to decrypt existing database. "
        "Refusing to start from an empty database.",
        file=sys.stderr,
    )
    return 1


def encrypt(input_path: Path, output_path: Path) -> int:
    if not os.environ.get("DB_KEY"):
        print("::error::DB_KEY is not configured.", file=sys.stderr)
        return 2
    result = openssl(
        [
            "-salt",
            "-pbkdf2",
            "-in",
            str(input_path),
            "-out",
            str(output_path),
            "-pass",
            "env:DB_KEY",
        ]
    )
    if result.returncode != 0:
        sys.stderr.buffer.write(result.stderr)
    return result.returncode


def main(argv: list[str]) -> int:
    if len(argv) != 4:
        usage()
        return 2

    mode = argv[1]
    input_path = Path(argv[2])
    output_path = Path(argv[3])

    if mode == "decrypt":
        return decrypt(input_path, output_path)
    if mode == "encrypt":
        return encrypt(input_path, output_path)

    usage()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
