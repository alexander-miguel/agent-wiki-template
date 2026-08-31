#!/usr/bin/env python3
"""Transcribe an audio file (a chat voice note, a recording) to text on stdout.

Usage: transcribe-audio.py <audio-file> [--model small] [--lang en]

Runs faster-whisper on the CPU of this host. No network calls once the model is
cached, no API key, no per-minute cost.

faster-whisper lives in its own virtualenv rather than the system Python. If
this script is started with an interpreter that cannot import it, it re-executes
itself with the venv interpreter. Point AGENT_WIKI_WHISPER_PYTHON at that
interpreter if it is not at the default location.
"""

import argparse
import os
import sys

VENV_PYTHON = os.environ.get(
    "AGENT_WIKI_WHISPER_PYTHON",
    os.path.expanduser("~/.venvs/whisper/bin/python"),
)
MODEL_DIR = os.environ.get(
    "AGENT_WIKI_WHISPER_MODEL_DIR",
    os.path.expanduser("~/.cache/whisper-models"),
)
DEFAULT_MODEL = os.environ.get("AGENT_WIKI_WHISPER_MODEL", "small")


def load_whisper():
    """Import faster_whisper, re-executing under the venv interpreter if needed."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        already_tried = os.environ.get("AGENT_WIKI_WHISPER_REEXEC") == "1"
        # Compare the literal paths, not realpath: a venv interpreter is a
        # symlink to the base one, so realpath makes them look identical.
        if already_tried or sys.executable == VENV_PYTHON \
                or not os.access(VENV_PYTHON, os.X_OK):
            sys.exit(
                "faster-whisper is not installed. Create the venv with:\n"
                "  python3 -m venv ~/.venvs/whisper\n"
                "  ~/.venvs/whisper/bin/pip install faster-whisper"
            )
        os.environ["AGENT_WIKI_WHISPER_REEXEC"] = "1"
        os.execv(VENV_PYTHON, [VENV_PYTHON, os.path.abspath(__file__), *sys.argv[1:]])
    return WhisperModel


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--model", default=DEFAULT_MODEL,
                    help="whisper model size: tiny, base, small, medium, large-v3")
    ap.add_argument("--lang", default=None,
                    help="force a language code, e.g. en or es; default is autodetect")
    ap.add_argument("--timestamps", action="store_true",
                    help="prefix each segment with its start time")
    args = ap.parse_args()

    if not os.path.isfile(args.audio):
        print(f"no such file: {args.audio}", file=sys.stderr)
        return 1

    WhisperModel = load_whisper()

    model = WhisperModel(
        args.model,
        device="cpu",
        compute_type="int8",
        download_root=MODEL_DIR,
        cpu_threads=os.cpu_count() or 2,
    )
    segments, info = model.transcribe(
        args.audio,
        language=args.lang,
        vad_filter=True,
        beam_size=1,
    )

    # Detection quality goes to stderr so stdout stays a clean transcript.
    print(f"[lang={info.language} p={info.language_probability:.2f} "
          f"dur={info.duration:.1f}s model={args.model}]", file=sys.stderr)

    for seg in segments:
        if args.timestamps:
            print(f"[{seg.start:6.1f}] {seg.text.strip()}")
        else:
            print(seg.text.strip())
    return 0


if __name__ == "__main__":
    sys.exit(main())
