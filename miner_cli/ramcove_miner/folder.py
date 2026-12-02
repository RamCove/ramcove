"""A submission as a folder: the engine files you changed, laid out by their path in the engine
(``vllm/v1/core/block_pool.py``), plus ``ramcove.json`` describing the change.

``ramcove-miner new`` starts one: it writes ``ramcove.json`` and copies in the current champion's version of
every file the champion changed and of any file you ask for. ``ramcove-miner submit <folder>`` turns it into
the artifact the subnet evaluates: a diff of every file in the folder against the engine at the commit the
profile pins (fetched from the engine's public repository), the manifest, packed and signed.

The patch is always taken against the pinned engine, not the champion: a candidate is built from the plain
engine plus its own patch, so a folder must carry the champion's changes as well as yours. ``new`` puts them
in, and ``submit`` refuses a folder that is missing a file the champion changed.
"""

from __future__ import annotations

import difflib
import fnmatch
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

META_FILE = "ramcove.json"
MECHANISMS = ("cache_storage", "retention", "allocation", "admission", "mixed")
DIFF_FILE = re.compile(r"^\+\+\+ b/(\S+)", re.M)
SKIP_DIRS = {".git", "__pycache__", ".venv", "node_modules"}
CACHE = Path(os.environ.get("RAMCOVE_ENGINE_CACHE", "~/.cache/ramcove/engine")).expanduser()

Fetch = Callable[[str, str, str], str | None]  # (repo, commit, path) -> file text, or None if absent there


class FolderError(ValueError):
    pass


def fetch_original(repo: str, commit: str, path: str) -> str | None:
    """The file as it is in the engine at ``commit``; None when the engine has no such file (a new file).
    Kept in a local cache, so each file is downloaded once per commit."""
    cached = CACHE / commit / path
    missing = CACHE / commit / (path + ".absent")
    if cached.exists():
        return cached.read_text()
    if missing.exists():
        return None
    url = f"https://raw.githubusercontent.com/{repo}/{commit}/{path}"
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            text = r.read().decode()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            missing.parent.mkdir(parents=True, exist_ok=True)
            missing.write_text("")
            return None
        raise FolderError(f"could not download {path} from {repo} at {commit[:8]}: HTTP {e.code}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise FolderError(f"could not download {path} from {repo} at {commit[:8]}: {e}") from e
    cached.parent.mkdir(parents=True, exist_ok=True)
    cached.write_text(text)
    return text


def slug(name: str) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", name.lower()).strip("-")
    s = (s or "change")[:64]
    return s if len(s) >= 3 else (s + "-change")[:64]


def changed_files(folder: Path) -> list[str]:
    """Every engine file in the folder, as an engine path (``vllm/...``)."""
    out = []
    for p in sorted(folder.rglob("*")):
        rel = p.relative_to(folder)
        if not p.is_file() or rel.parts[0] in SKIP_DIRS or any(part in SKIP_DIRS for part in rel.parts):
            continue
        if (
            rel.as_posix() == META_FILE
            or p.name.startswith(".")
            or p.suffix in (".pyc",)
            or rel.parts[0] != "vllm"
        ):
            continue
        out.append(rel.as_posix())
    return out


def check_paths(paths: list[str], engine: dict) -> None:
    bad = []
    for p in paths:
        if any(fnmatch.fnmatch(p, g) for g in engine.get("forbidden_paths", [])):
            bad.append(f"{p} is in a forbidden path")
        elif not any(fnmatch.fnmatch(p, g) for g in engine.get("allowed_paths", [])):
            bad.append(f"{p} is outside the allowed paths")
    if bad:
        allowed = ", ".join(engine.get("allowed_paths", []))
        raise FolderError("; ".join(bad) + f". Allowed: {allowed}")


def _file_diff(path: str, old: str | None, new: str) -> str:
    a = [] if old is None else old.splitlines(keepends=True)
    b = new.splitlines(keepends=True)
    head = f"diff --git a/{path} b/{path}\n" + ("new file mode 100644\n" if old is None else "")
    body = []
    for line in difflib.unified_diff(a, b, "/dev/null" if old is None else f"a/{path}", f"b/{path}", n=3):
        body.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return head + "".join(body) if body else ""


def build_patch(folder: Path, engine: dict, fetch: Fetch | None = None) -> tuple[str, list[str]]:
    """The folder against the pinned engine: one unified diff, and the paths it changes."""
    fetch = fetch or fetch_original
    paths = changed_files(folder)
    if not paths:
        raise FolderError(f"{folder} holds no engine files: put your changed files under {folder}/vllm/...")
    check_paths(paths, engine)
    parts, changed = [], []
    for path in paths:
        try:
            new = (folder / path).read_text()
        except UnicodeDecodeError as e:
            raise FolderError(f"{path} is not UTF-8 text") from e
        d = _file_diff(path, fetch(engine["repo"], engine["commit"], path), new)
        if d:
            parts.append(d)
            changed.append(path)
    if not parts:
        raise FolderError("every file in the folder is identical to the engine: there is no change to submit")
    return "".join(parts), changed


def read_meta(folder: Path) -> dict:
    path = folder / META_FILE
    if not path.exists():
        raise FolderError(f"{path} is missing: start the folder with `ramcove-miner new {folder}`")
    try:
        meta = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise FolderError(f"{path} is not valid JSON: {e}") from e
    method = str(meta.get("method", "")).strip()
    if len(method) < 10 or method.startswith("Describe "):
        raise FolderError(f'write what your change does in "method" in {path} (10 characters or more)')
    if meta.get("mechanism") not in MECHANISMS:
        raise FolderError(f'"mechanism" in {path} must be one of: {", ".join(MECHANISMS)}')
    return meta


def manifest(meta: dict, folder: Path, hotkey: str, profile: dict, champion_version: int) -> dict:
    return {
        "schema": "ramcove.manifest/1",
        "profile_id": profile["profile_id"],
        "profile_version": profile["version"],
        "hotkey": hotkey,
        "lineage": slug(meta.get("lineage") or folder.name),
        "parent_champion_version": champion_version,
        "method": meta["method"].strip(),
        "mechanism": meta["mechanism"],
        "license": meta.get("license", "Apache-2.0"),
        "third_party": meta.get("third_party", []),
    }


def champion_paths(patches: list[str]) -> list[str]:
    return sorted({p for text in patches for p in DIFF_FILE.findall(text)})


def require_champion_files(folder: Path, patches: list[str]) -> None:
    missing = [p for p in champion_paths(patches) if not (folder / p).exists()]
    if missing:
        raise FolderError(
            "the champion changed " + ", ".join(missing) + "; your folder must carry its version of each "
            "(start the folder with `ramcove-miner new`, or copy them in), or your submission would undo it"
        )


def start_folder(
    folder: Path, files: list[str], engine: dict, patches: list[str], fetch: Fetch | None = None
) -> list[str]:
    """Create the folder: ramcove.json and the champion's version of its changed files plus ``files``."""
    fetch = fetch or fetch_original
    if folder.exists() and any(folder.iterdir()):
        raise FolderError(f"{folder} exists and is not empty")
    wanted = sorted(set(champion_paths(patches)) | set(files))
    check_paths(wanted, engine)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        for path in wanted:
            text = fetch(engine["repo"], engine["commit"], path)
            if text is None and path in files:
                raise FolderError(f"{path} does not exist in the engine; create it in the folder yourself")
            if text is not None:
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                (work / path).write_text(text)
        patch_bin = shutil.which("patch") if patches else None
        if patches and not patch_bin:
            raise FolderError("the `patch` program is needed to apply the champion's changes; install it")
        for text in patches:  # the champion's changes, in order
            r = subprocess.run(  # noqa: S603 - fixed arguments; the patch text goes in on stdin
                [patch_bin, "-p1", "--forward", "--batch", "--silent"],
                cwd=work,
                input=text,
                text=True,
                capture_output=True,
            )
            if r.returncode != 0:
                raise FolderError(f"the champion's patch did not apply: {(r.stdout + r.stderr)[-300:]}")
        folder.mkdir(parents=True, exist_ok=True)
        for path in wanted:
            src = work / path
            if src.exists():
                (folder / path).parent.mkdir(parents=True, exist_ok=True)
                (folder / path).write_text(src.read_text())
    meta = {
        "lineage": slug(folder.name),
        "method": "Describe what your change does and why it serves more requests (10 characters or more).",
        "mechanism": "allocation",
        "license": "Apache-2.0",
        "third_party": [],
    }
    (folder / META_FILE).write_text(json.dumps(meta, indent=2) + "\n")
    return wanted
