"""Immutable, local-only asset set for the selected Korean speech model."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from syllva.stt_local import TranscriptionRefused

MODEL_ID = "voyagar/BuzzASR-korean-mlx-8bit"
REVISION = "b73fdad446cfa19ad50dd919d06d7f96af1726ff"
DIRECTORY_NAME = "buzzasr-ko-mlx-8bit-" + REVISION
WEIGHTS = "model.safetensors"
FILES = (
    ("added_tokens.json", 34648, "3c51f66c4c21f9e126970078f11ae77a78c74aee8df606ee9daba86e467108e0"),
    ("config.json", 1490, "f4d6796b3165bf2b0cb2737218dae092a218088a02e42253eab976752d1dbd8f"),
    ("generation_config.json", 3942, "835706bf8250bd58f79499c30dd0b751531d51f05c3df4469e70e41ddfdfe1ca"),
    ("merges.txt", 493869, "2df2990a395e35e8dfbc7511e08c12d56018d8d04691e0133e5d63b21e154dc6"),
    ("model.safetensors", 1644890110, "51e3f3401548cc97e22b21b12fd3fbbc846f119d38a100d9d8af777a59bf5d78"),
    ("model.safetensors.index.json", 151144, "0035a67146f656282ab958a2f8381cdaa7ffca44e61fa6ca1141ed3dfb3cfdac"),
    ("normalizer.json", 52666, "bf1c507dc8724ca9cf9903640dacfb69dae2f00edee4f21ceba106a7392f26dd"),
    ("preprocessor_config.json", 357, "654cf18d3e163b948ceaf9766da56ce0b52de265d58673cf61c9376f126bd499"),
    ("special_tokens_map.json", 2186, "baea4ea09372eb4fca86b4e4346139fd73cb807d5087e9de0948e971739c3e74"),
    ("tokenizer.json", 3930645, "5c1bf30c9e716e1477bedef846b01be0013daecb89e9e3ef7ab89b23c178df1b"),
    ("tokenizer_config.json", 282873, "3c75940dfce3a294fca7041a5faff011677f1b68fa85e47511bb8cf6dccaded6"),
    ("vocab.json", 835528, "6788c80b082e9b0d1393147d3a3e62ba19285ac0c82ace8e5ef00f37ead58971"),
)


def model_directory(root: Path) -> Path:
    return root / "speech-models" / DIRECTORY_NAME


def mac_model_root(home: Path) -> Path:
    # Independent of the chosen library, its backup and the installed .app.
    return home / "Library" / "Application Support" / "Syllva Runtime"


def _stamp(stream: BinaryIO) -> tuple[int, int, int]:
    info = os.fstat(stream.fileno())
    return info.st_size, info.st_ctime_ns, info.st_mtime_ns


@dataclass(frozen=True)
class ModelAssets:
    weights: BinaryIO
    metadata: dict[str, bytes]


@contextmanager
def verified_assets(directory: Path) -> Iterator[ModelAssets]:
    """Hash bounded regular files; retain the opened weights inode, never reopen by name."""
    with ExitStack() as stack:
        try:
            # No symlink (including a symlink in the application-managed parent).
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
            parent = os.open(directory.parent, flags)
            stack.callback(os.close, parent)
            folder = os.open(directory.name, flags, dir_fd=parent)
            stack.callback(os.close, folder)
            metadata = {}
            weight = None
            for name, size, expected in FILES:
                fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
                stack.callback(os.close, fd)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    raise TranscriptionRefused("MODEL_ASSET_INVALID")
                stream = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
                before = _stamp(stream)
                if info.st_size != size:
                    raise TranscriptionRefused("MODEL_ASSET_INVALID")
                digest = hashlib.sha256()
                captured = bytearray()
                remaining = size
                while remaining:
                    chunk = stream.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise TranscriptionRefused("MODEL_ASSET_INVALID")
                    digest.update(chunk)
                    remaining -= len(chunk)
                    if name != WEIGHTS:
                        captured.extend(chunk)
                if stream.read(1) or digest.hexdigest() != expected or _stamp(stream) != before:
                    raise TranscriptionRefused("MODEL_ASSET_INVALID")
                if name == WEIGHTS:
                    stream.seek(0)
                    weight, stamp = stream, before
                else:
                    metadata[name] = bytes(captured)
            if weight is None:
                raise TranscriptionRefused("MODEL_ASSET_MISSING")
        except FileNotFoundError:
            raise TranscriptionRefused("MODEL_ASSET_MISSING") from None
        except OSError:
            raise TranscriptionRefused("MODEL_ASSET_INVALID") from None
        yield ModelAssets(weight, metadata)
        # Synchronous MLX evaluation finishes inside this scope. Atomic replacement
        # cannot redirect the open fd; reject in-place edits to the checked bytes.
        if _stamp(weight) != stamp:
            raise TranscriptionRefused("MODEL_ASSET_INVALID")


def validate_model(directory: Path) -> None:
    with verified_assets(directory):
        pass
