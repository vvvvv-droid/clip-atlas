from __future__ import annotations

import json
import subprocess
from pathlib import Path

from clip_atlas.sources import compute_bytes_fnv1a, compute_file_fingerprint

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "clip_atlas" / "render" / "templates" / "js"


def _run_node_eval(script: str) -> str:
    proc = subprocess.run(
        ["node", "-e", script],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    return proc.stdout.strip()


def test_fnv1a_cross_language_golden_vectors(tmp_path: Path) -> None:
    fp_js = (JS_DIR / "fingerprint.js").as_posix()
    vectors: list[tuple[str, bytes]] = [
        ("empty", b""),
        ("small", b"clip-atlas-hello-world-12345"),
        ("exact_512k", bytes((i * 31) % 256 for i in range(524_288))),
        ("boundary_512k_plus_1", bytes((i * 17 + 3) % 256 for i in range(524_289))),
        ("large_600k", bytes((i * 13 + 7) % 256 for i in range(600_000))),
    ]

    for name, payload in vectors:
        py_hex = compute_bytes_fnv1a(payload)
        bin_file = tmp_path / f"{name}.bin"
        bin_file.write_bytes(payload)
        fp_file = compute_file_fingerprint(bin_file)
        assert fp_file.edge_fnv1a_hex == py_hex

        node_script = (
            f"const fs = require('fs');"
            f"require({json.dumps(fp_js)});"
            f"const buf = fs.readFileSync({json.dumps(bin_file.as_posix())});"
            f"console.log(globalThis.ClipAtlas.fingerprint.computeBytesFnv1a(buf, buf.length));"
        )
        js_hex = _run_node_eval(node_script)
        assert js_hex == py_hex, f"Vector '{name}' mismatch: py={py_hex} vs js={js_hex}"


def test_search_js_chinese_bigram_and_mixed_english() -> None:
    search_js = (JS_DIR / "search.js").as_posix()
    cues = [
        {"id": 0, "text_primary": "人工智能视频检索工具", "text_secondary": "AI Video Search"},
        {"id": 1, "text_primary": "离线单文件零依赖", "text_secondary": "Offline Single HTML"},
        {"id": 2, "text_primary": "剪辑师时间轴导出", "text_secondary": "EDL Timeline Export"},
    ]
    node_script = (
        f"require({json.dumps(search_js)});"
        f"const S = globalThis.ClipAtlas.search;"
        f"const idx = S.buildIndex({json.dumps(cues, ensure_ascii=False)});"
        f"console.log(JSON.stringify({{"
        f"  cjk: S.searchIndex(idx, '视频检索'),"
        f"  eng: S.searchIndex(idx, 'offline html'),"
        f"  single: S.searchIndex(idx, '剪'),"
        f"  miss: S.searchIndex(idx, '不存在的词')"
        f"}}));"
    )
    out = json.loads(_run_node_eval(node_script))
    assert out["cjk"] == [0]
    assert out["eng"] == [1]
    assert out["single"] == [2]
    assert out["miss"] == []
