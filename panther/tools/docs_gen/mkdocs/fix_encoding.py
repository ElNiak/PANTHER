#!/usr/bin/env python3
"""Script to check and fix encoding issues in markdown files."""

from pathlib import Path
from typing import List, Optional, Tuple

import chardet


def fix_file_encoding(file_path: Path) -> Optional[Tuple[str, float]]:
    """Detect the encoding of a file and convert it to UTF-8 if needed.

    Args:
        file_path: Path to the file to fix.

    Returns:
        The encoding the file was converted from, as chardet guessed it, and
        the guess's confidence from 0 to 1; None for a file that already reads
        as UTF-8.

    Raises:
        OSError: If the file cannot be read or written.
        LookupError: If Python does not know the guessed encoding.
        ValueError: If chardet names no encoding, or the file is not text in
            the one it names. The file then keeps its bytes.
    """
    print(f"Checking {file_path}")

    try:
        # Try to read as UTF-8 first
        with open(file_path, encoding="utf-8") as f:
            f.read()
        return None  # No need to fix
    except UnicodeDecodeError:
        # If that fails, detect encoding and convert
        with open(file_path, "rb") as f:
            raw_data = f.read()

        result = chardet.detect(raw_data)
        encoding = result["encoding"]
        confidence = result["confidence"]

        print(
            f"  Detected encoding: {encoding} with {confidence * 100:.1f}% confidence"
        )

        if not encoding:
            raise ValueError("its encoding could not be guessed")

        # chardet's guess is written whatever its confidence; the docs build
        # runs this only on its generated copy, never the source, and warns
        # with the guess. Run as a script, the module's own __main__ entry point
        # runs it in place on every markdown file under the current directory.
        # Encoded before the file is opened, so that a failure leaves its bytes.
        content = raw_data.decode(encoding).encode("utf-8")
        with open(file_path, "wb") as f:
            f.write(content)
        print(f"  Fixed: Converted from {encoding} to UTF-8")
        return encoding, confidence


def fix_tree_encoding(
    root: Path,
) -> Tuple[List[Path], List[Tuple[Path, str, float]], List[Tuple[Path, str]]]:
    """Convert every non-UTF-8 markdown file under a directory to UTF-8.

    Each ``.md`` file under ``root`` goes through ``fix_file_encoding``, so a
    file that already reads as UTF-8 is left byte-identical.

    Args:
        root: Directory searched recursively for ``.md`` files.

    Returns:
        The files checked, each file converted with the encoding guessed for it
        and the guess's confidence from 0 to 1, and each file that could not be
        processed with its error message.
    """
    # Find all markdown files; a folder can carry the suffix too
    md_files = [path for path in root.glob("**/*.md") if not path.is_dir()]
    fixed_files = []
    error_files = []

    for md_file in md_files:
        try:
            guess = fix_file_encoding(md_file)
            if guess is not None:
                fixed_files.append((md_file, *guess))
        except Exception as e:
            print(f"Error processing {md_file}: {e}")
            error_files.append((md_file, str(e)))

    return md_files, fixed_files, error_files


def main():
    """Find and fix all markdown files with encoding issues."""
    md_files, fixed_files, error_files = fix_tree_encoding(Path.cwd())

    print("\nEncoding Fix Report:")
    print(f"Total files checked: {len(md_files)}")
    print(f"Files fixed: {len(fixed_files)}")
    print(f"Files with errors: {len(error_files)}")

    if fixed_files:
        print("\nFixed files:")
        for file, _encoding, _confidence in fixed_files:
            print(f"  {file}")

    if error_files:
        print("\nFiles with errors:")
        for file, error in error_files:
            print(f"  {file}: {error}")


if __name__ == "__main__":
    main()
