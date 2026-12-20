"""Download and verify the semantic-duplicate ONNX model and tokenizer (PRD-024 F2).

Usage: python scripts/fetch_semantic_model.py [--dir DIR]

Stdlib only. It loads `app/services/semantic_model.py` by path, so it needs neither
the `app` package nor any secret (the Dockerfile runs it before `COPY . .`). Each
file is skipped when it is present with the pinned SHA-256; otherwise it streams to
`<name>.part` while hashing and is renamed into place only on a match. A mismatch
deletes the partial file and exits 1. Exit 0 means both files are present and verified.
"""

import argparse
import hashlib
import importlib.util
import os
import sys
import urllib.request
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_pins():
    path = _REPO_ROOT / "app" / "services" / "semantic_model.py"
    spec = importlib.util.spec_from_file_location("_semantic_model_pins", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _fetch_one(directory, name, url, expected, opener, pins):
    target = directory / name
    if target.is_file() and pins.sha256_file(target) == expected:
        print(f"{name}: skipped (present, hash ok)")
        return True
    part = directory / (name + ".part")
    digest = hashlib.sha256()
    with opener(url) as response, open(part, "wb") as out:
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            digest.update(chunk)
            out.write(chunk)
    if digest.hexdigest() != expected:
        part.unlink()
        print(f"{name}: hash mismatch (expected {expected[:12]}, got {digest.hexdigest()[:12]}); file not kept")
        return False
    os.replace(part, target)
    print(f"{name}: ok")
    return True


def main(argv=None, opener=urllib.request.urlopen) -> int:
    pins = _load_pins()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--dir",
        default=os.environ.get("DUPLICATE_SEMANTIC_MODEL_DIR") or pins.DEFAULT_MODEL_DIR,
        help="target directory (default: $DUPLICATE_SEMANTIC_MODEL_DIR, else models/minilm-l6-v2)",
    )
    args = parser.parse_args(argv)
    directory = pins.resolve_model_dir(args.dir)
    directory.mkdir(parents=True, exist_ok=True)
    ok = True
    for name, url, expected in pins.FILES:
        ok = _fetch_one(directory, name, url, expected, opener, pins) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
