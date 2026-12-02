"""A submission folder becomes a patch that applies to the pinned engine and reproduces the folder exactly."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from ramcove_miner import folder as f

ENGINE = {
    "repo": "vllm-project/vllm",
    "commit": "c0ffee" * 6 + "abcd",
    "allowed_paths": ["vllm/v1/core/*", "vllm/v1/core/**", "vllm/v1/attention/**"],
    "forbidden_paths": ["vllm/entrypoints/**"],
}
ORIGINALS = {
    "vllm/v1/core/block_pool.py": "# SPDX\nimport weakref\n\n\ndef f():\n    return 1\n",
    "vllm/v1/core/no_newline.py": "A = 1\nB = 2",
}


def fetch(repo, commit, path):
    assert (repo, commit) == (ENGINE["repo"], ENGINE["commit"])
    return ORIGINALS.get(path)


def write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


def apply(patch: str, tmp: Path) -> Path:
    """Apply the patch with GNU patch to a copy of the originals, as the worker does inside the engine image."""
    tree = tmp / "engine"
    for rel, text in ORIGINALS.items():
        write(tree, rel, text)
    r = subprocess.run(
        [shutil.which("patch"), "-p1", "--forward", "--batch"],
        cwd=tree,
        input=patch,
        text=True,
        capture_output=True,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "fuzz" not in r.stdout, r.stdout
    return tree


def test_the_patch_reproduces_the_folder_on_the_engine(tmp_path):
    sub = tmp_path / "my-change"
    write(
        sub,
        "vllm/v1/core/block_pool.py",
        ORIGINALS["vllm/v1/core/block_pool.py"].replace("return 1", "return 2"),
    )
    write(sub, "vllm/v1/core/no_newline.py", "A = 1\nB = 3")  # still no newline at the end
    write(sub, "vllm/v1/attention/new_kernel.py", "X = 1\n")  # a new file
    write(sub, f.META_FILE, "{}")
    write(sub, "vllm/v1/core/__pycache__/block_pool.cpython-312.pyc", "junk")
    patch, changed = f.build_patch(sub, ENGINE, fetch)
    assert changed == [
        "vllm/v1/attention/new_kernel.py",
        "vllm/v1/core/block_pool.py",
        "vllm/v1/core/no_newline.py",
    ]
    tree = apply(patch, tmp_path)
    for rel in changed:
        assert (tree / rel).read_text() == (sub / rel).read_text(), rel


def test_identical_files_are_no_change_and_paths_must_be_allowed(tmp_path):
    sub = tmp_path / "same"
    write(sub, "vllm/v1/core/block_pool.py", ORIGINALS["vllm/v1/core/block_pool.py"])
    with pytest.raises(f.FolderError, match="identical"):
        f.build_patch(sub, ENGINE, fetch)
    write(sub, "vllm/entrypoints/api.py", "x\n")
    with pytest.raises(f.FolderError, match="forbidden"):
        f.build_patch(sub, ENGINE, fetch)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(f.FolderError, match="no engine files"):
        f.build_patch(empty, ENGINE, fetch)


def test_new_folder_carries_the_champions_changes_and_the_files_asked_for(tmp_path):
    champion = (
        "diff --git a/vllm/v1/core/block_pool.py b/vllm/v1/core/block_pool.py\n"
        "--- a/vllm/v1/core/block_pool.py\n+++ b/vllm/v1/core/block_pool.py\n"
        "@@ -1,2 +1,3 @@\n # SPDX\n+CHAMPION = 1\n import weakref\n"
    )
    sub = tmp_path / "Next Idea"
    made = f.start_folder(sub, ["vllm/v1/core/no_newline.py"], ENGINE, [champion], fetch)
    assert made == ["vllm/v1/core/block_pool.py", "vllm/v1/core/no_newline.py"]
    assert "CHAMPION = 1" in (sub / "vllm/v1/core/block_pool.py").read_text()
    meta = json.loads((sub / f.META_FILE).read_text())
    assert meta["lineage"] == "next-idea" and meta["license"] == "Apache-2.0"
    with pytest.raises(f.FolderError, match="write what your change does"):
        f.read_meta(sub)  # the placeholder description must be replaced
    (sub / "vllm/v1/core/block_pool.py").unlink()
    with pytest.raises(f.FolderError, match="the champion changed vllm/v1/core/block_pool.py"):
        f.require_champion_files(sub, [champion])
    with pytest.raises(f.FolderError, match="not empty"):
        f.start_folder(sub, [], ENGINE, [], fetch)


def test_the_manifest_comes_from_the_folder_the_profile_and_the_signer():
    meta = {"method": "Keeps idle prefixes resident longer.", "mechanism": "retention"}
    m = f.manifest(meta, Path("Keep Prefixes"), "5Hot", {"profile_id": "p", "version": "1.2.0"}, 3)
    assert m["lineage"] == "keep-prefixes" and m["parent_champion_version"] == 3 and m["hotkey"] == "5Hot"
    assert (m["profile_id"], m["profile_version"], m["license"], m["mechanism"]) == (
        "p",
        "1.2.0",
        "Apache-2.0",
        "retention",
    )
