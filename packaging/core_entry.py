"""Entry of the packaged Core sidecar (implementation spec §13.6).

The bundle is the Core only: it accepts ``core --stdio`` / ``core --self-check`` (the
leading ``core`` is optional) plus a bundle-only transcription diagnostic.
"""

from __future__ import annotations

import json
import sys

from syllva.cli.main import main

MODES = {"--stdio", "--self-check"}


def run(argv: list[str]) -> int:
    args = argv[1:] if argv[:1] == ["core"] else argv
    if args == ["--self-check-mlx"]:
        from syllva.stt_mlx import gpu_self_check

        ok = gpu_self_check()
        print(json.dumps({"ok": ok, "detail": "fixed offline MLX runtime"}))
        return 0 if ok else 1
    if args == ["--self-check-transcription"]:
        from syllva.core.transcription_selfcheck import self_check

        report = self_check()
        print(json.dumps(report))
        return 0 if report["ok"] else 1
    if len(args) != 1 or args[0] not in MODES:
        sys.stderr.write("usage: syllva-core [core] --stdio | --self-check | --self-check-transcription | --self-check-mlx\n")
        return 2
    return main(["core", args[0]])


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
