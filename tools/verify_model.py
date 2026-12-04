"""校验 IndexTTS 2.5 模型目录是否与 desktop_model_manifest.json 完全一致。

用法:
    python verify_model.py <模型目录> [manifest路径]
"""
import hashlib
import json
import os
import sys


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: verify_model.py <model_dir> [manifest]")
        return 2
    positional = [a for a in sys.argv[1:] if not a.startswith("--")]
    model_dir = positional[0]
    manifest_path = positional[1] if len(positional) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "indextts25-desktop-t8", "desktop_model_manifest.json",
    )
    with open(manifest_path, "r", encoding="utf-8") as handle:
        manifest = json.load(handle)

    files = manifest["files"]
    missing, size_bad, hash_bad, ok = [], [], [], 0
    do_hash = "--hash" in sys.argv
    for rel, meta in files.items():
        full = os.path.join(model_dir, rel.replace("/", os.sep))
        if not os.path.isfile(full):
            missing.append(rel)
            continue
        actual = os.path.getsize(full)
        if actual != meta["size"]:
            size_bad.append(f"{rel}: {actual} != {meta['size']}")
            continue
        if do_hash and sha256_of(full) != meta["sha256"]:
            hash_bad.append(rel)
            continue
        ok += 1

    total = len(files)
    print(f"manifest: bundle {manifest['bundleVersion']} rev {manifest['modelRevision'][:12]}")
    print(f"目录: {model_dir}")
    print(f"通过 {ok}/{total}")
    for title, items in (("缺失", missing), ("大小不符", size_bad), ("哈希不符", hash_bad)):
        if items:
            print(f"\n[{title}] {len(items)} 项")
            for item in items:
                print("  -", item)
    if not (missing or size_bad or hash_bad):
        print("\n结论: 模型目录完整可用")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
