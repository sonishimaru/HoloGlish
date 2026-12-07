"""収集済み索引(SQLite)を静的サイトへ書き出す。

サーバ無しで、ブラウザ内(クライアントサイド)で検索できる静的サイトを生成する。
GitHub Pages 等にそのまま公開でき、収集した索引を「キャッシュ」として持ち歩ける。

設計（索引 version 5）— 「必要な発話だけを取りに行く」:
  - **n-gram 索引が「どの動画に在るか」まで持つ**。動画を投稿日の新しい順に
    並べ、MASK_GROUP 本ずつの「グループ」に分ける。索引は
    gram → [group, mask, group, mask, ...] の平坦配列で、mask はそのグループ内の
    どの動画にその gram が在るかを示すビット列。
    動画IDを直接並べるより桁違いに小さく、かつ動画単位まで絞り込める。
  - **本文は動画単位のファイル**（v/<video_id>.json）。クライアントは索引で
    絞った候補動画だけを、新しい順に、必要件数が埋まるまで取りに行く。
    その語を含まない動画はダウンロードしない。
  - 1文字クエリ用に uni（1-gram）索引も持つため、1文字でも全走査しない。
  - メンバー/ブランチは manifest の動画別配列で判定するので、絞り込み検索でも
    候補を先に間引ける。
  - 照合は**正規化テキスト**（normalize.py: NFKC・小文字化・空白除去・カナ→かな）。

出力構成（out_dir 直下）:
  index.html
  static/{app.js, api.js, style.css, config.js}
  static/idx/manifest.json      版・動画一覧(新しい順)・動画別メンバー/ブランチ・facets・stats
  static/idx/uni/<k>.json.gz    1-gram → [group, mask, ...]
  static/idx/bi/<k>.json.gz     2-gram → [group, mask, ...]
  static/idx/tri/<k>.json.gz    3-gram → [group, mask, ...]
  static/idx/v/<video_id>.json.gz  {meta, segs}
  static/idx/suggest.json.gz    入力補完の候補語彙（実際に話されている言い回し）と
                                メンバーの愛称辞書（config/aliases.yaml を検査したもの）

索引本体は gzip（.json.gz）で書き出す。GitHub Pages のデプロイは合計サイズが
約3.5GBを超えると「成功と報告されるのに配信へ反映されない」壁があり
（2026-10-27 に実際に到達）、生JSONのままでは全アーカイブを配りきれない。
クライアント(api.js)は DecompressionStream('gzip') でブラウザ内展開する。
manifest.json と coverage.json は監視やスプレッドシート連携が直接読むため
平文のまま残す（どちらも小さい）。
"""

from __future__ import annotations

import gzip
import json
import os
import shutil
import sqlite3
from array import array
from typing import Any, Callable, Dict, List, Optional, Set

from .aliases import ALIASES_PATH, build_alias_block, load_aliases
from .normalize import normalize
from .suggest import SAMPLE_MAX, build_suggestions
from server import search as _search

WEB_DIR = os.path.join(os.path.dirname(__file__), os.pardir, "web")

_ASSETS = ["app.js", "api.js", "style.css"]

# マスク1つが受け持つ動画数。JS のビット演算は 32bit 符号付きなので 30 未満に保つ。
MASK_GROUP = 24

# n-gram 索引の分割数は、書き出すたびにデータ量から決める。
# 検索1回で、クエリに出てくる gram のバケットを必ず取得する。以前は分割数を固定
# （uni 64 / bi 512 / tri 2048。777万発話で 1バケット 30KB 台になる値）にしていたが、
# データが 1.46億発話に増えて 1バケット ~630KB（約20倍）に膨らみ、3文字以上の
# 検索は動画を読む前に索引だけで 0.6〜1.9MB を取っていた。
# 分割を増やしてもファイル数が増えるだけで総量は変わらないので、1バケットが
# BUCKET_TARGET_BYTES 以下になる最小の2の冪を選ぶ（manifest に書き、api.js はそれを読む）。
BUCKET_TARGET_BYTES = 64 * 1024
# gzip 後の「postings の整数1個あたり」のバイト数（キーの分も平均に含む）。
# 本番データ（2026-11、57,998本）の公開バケットで実測: uni 2.32 / bi 1.97 / tri 1.98。
# 整数の桁数でほぼ決まるので安定している。外れても1バケットの大きさが倍か半分になるだけ。
GZ_BYTES_PER_INT = {"uni": 2.3, "bi": 2.0, "tri": 2.0}
MIN_BUCKETS = 8
MAX_BUCKETS = 1 << 17  # 安全上限（131,072）

INDEX_VERSION = 5


def _ngrams(text: str, n: int) -> Set[str]:
    return {text[i : i + n] for i in range(len(text) - n + 1)} if len(text) >= n else set()


def bucket_count(total_ints: int, kind: str) -> int:
    """postings の総整数数から、1バケットが目標以下になる最小の2の冪を返す。"""
    est = total_ints * GZ_BYTES_PER_INT[kind]
    n = MIN_BUCKETS
    while n < MAX_BUCKETS and est / n > BUCKET_TARGET_BYTES:
        n *= 2
    return n


def gram_bucket(gram: str, buckets: int) -> int:
    """gram を安定ハッシュでバケットへ割り当てる。

    web/api.js の gramBucket と同じ計算（FNV-1a 32bit / UTF-8 バイト列）。
    ブラウザ側に依存を持ち込まずに同じ分配を再現できるものを選んでいる。
    """
    h = 2166136261
    for byte in gram.encode("utf-8"):
        h ^= byte
        h = (h * 16777619) & 0xFFFFFFFF
    return h % buckets


def _ordered_vids(videos: Dict[str, Dict[str, Any]]) -> List[str]:
    """投稿日の新しい順に並べる（日付なしは末尾）。同日は video_id で安定化。"""
    return sorted(
        videos,
        key=lambda v: (videos[v].get("published_at") or "", v),
        reverse=True,
    )


def _video_meta(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    videos: Dict[str, Dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT video_id, member, member_ja, branch, lang, title, url, published_at, sub_kind FROM videos"
    ):
        videos[r["video_id"]] = {
            "member": r["member"] or "",
            "member_ja": r["member_ja"] or "",
            "branch": r["branch"] or "",
            "lang": r["lang"] or "",
            "title": r["title"] or "",
            "url": r["url"] or f"https://www.youtube.com/watch?v={r['video_id']}",
            "published_at": r["published_at"] or "",
            "sub_kind": r["sub_kind"] or "",
        }
    return videos


def _segs_for(conn: sqlite3.Connection, video_id: str) -> List[List[Any]]:
    return [
        [r["start"], r["dur"], r["text"], r["lang"] or ""]
        for r in conn.execute(
            "SELECT start, dur, text, lang FROM segments WHERE video_id = ? ORDER BY start",
            (video_id,),
        )
    ]


def _build_index(
    conn: sqlite3.Connection,
    on_video: Optional[Callable[[str, Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """manifest と n-gram 索引を、動画1本ずつのストリーミングで構築する。

    全発話を一括でメモリへ載せる作りだと、数千万発話の実データで Pages ビルドの
    ランナーが物理メモリを使い切って落ちる（2026-09-25 に OOM で2連続失敗）。
    動画単位に読み → n-gram を索引へ反映 → on_video へ渡して手放す、を繰り返す。
    postings は [group, mask, ...] の平坦な C 配列（array）で持ち、Python
    オブジェクトのオーバーヘッドを避ける。動画は新しい順に処理するため
    group は単調増加で、配列は常に整列済み。
    """
    videos = _video_meta(conn)
    vids = _ordered_vids(videos)

    facets = _search.facets(conn)
    member_ix = {m["value"]: i for i, m in enumerate(facets.get("members", []))}
    branch_ix = {b: i for i, b in enumerate(facets.get("branches", []))}

    # gram → array([group, mask, group, mask, ...])
    uni: Dict[str, array] = {}
    bi: Dict[str, array] = {}
    tri: Dict[str, array] = {}

    seg_total = 0
    for i, vid in enumerate(vids):
        group, bit = i // MASK_GROUP, 1 << (i % MASK_GROUP)
        segs = _segs_for(conn, vid)
        seg_total += len(segs)
        g1: Set[str] = set()
        g2: Set[str] = set()
        g3: Set[str] = set()
        for seg in segs:
            norm = normalize(seg[2])
            g1 |= set(norm)
            g2 |= _ngrams(norm, 2)
            g3 |= _ngrams(norm, 3)
        for index, grams in ((uni, g1), (bi, g2), (tri, g3)):
            for g in grams:
                a = index.get(g)
                if a is None:
                    index[g] = array("i", (group, bit))
                elif a[-2] == group:
                    a[-1] |= bit
                else:
                    a.append(group)
                    a.append(bit)
        if on_video is not None:
            on_video(vid, {"meta": videos[vid], "segs": segs})

    # 分割数はデータ量で決める（モジュール先頭の BUCKET_TARGET_BYTES 参照）
    counts = {
        kind: bucket_count(sum(len(a) for a in index.values()), kind)
        for kind, index in (("uni", uni), ("bi", bi), ("tri", tri))
    }

    manifest = {
        "version": INDEX_VERSION,
        # 索引ファイル（uni/bi/tri・v・suggest）は gzip 配信（.json.gz）。
        # クライアントはこのフラグで拡張子と展開の要否を切り替える。
        "gz": True,
        "videos": len(vids),
        "segments": seg_total,
        "mask_group": MASK_GROUP,
        "uni_buckets": counts["uni"],
        "bi_buckets": counts["bi"],
        "tri_buckets": counts["tri"],
        # 新しい順の動画ID。索引の group/mask はこの並びの位置を指す。
        "vids": vids,
        # 絞り込みを索引段階で効かせるための動画別メンバー/ブランチ（facets 内の位置）
        "vmem": [member_ix.get(videos[v]["member"], -1) for v in vids],
        "vbr": [branch_ix.get(videos[v]["branch"], -1) for v in vids],
        "facets": facets,
        "stats": _search.stats(conn),
    }
    return {
        "manifest": manifest,
        "uni_index": uni,
        "bi_index": bi,
        "tri_index": tri,
    }


def build_index_files(conn: sqlite3.Connection) -> Dict[str, Any]:
    """索引一式（manifest / uni・bi・tri 索引 / 動画別データ）を返す。

    全動画の本文をメモリに持つため、テスト・小規模データ用。
    実データの書き出しは :func:`export_site`（ストリーミング）を使う。
    """
    payloads: Dict[str, Dict[str, Any]] = {}
    idx = _build_index(conn, lambda vid, p: payloads.__setitem__(vid, p))
    for key in ("uni_index", "bi_index", "tri_index"):
        idx[key] = {g: list(a) for g, a in idx[key].items()}
    idx["videos"] = payloads
    return idx


def _split_grams(index: Dict[str, Any], buckets: int) -> Dict[int, Dict[str, Any]]:
    """gram 索引をハッシュでバケットへ分割する。postings は list / array どちらでも。"""
    out: Dict[int, Dict[str, Any]] = {}
    for gram, postings in index.items():
        out.setdefault(gram_bucket(gram, buckets), {})[gram] = postings
    return out


def may_occur(idx: Dict[str, Any], key: str) -> bool:
    """正規化済みの ``key`` を含む動画があり得るか（索引の n-gram が同じ動画に揃うか）。

    クライアントの候補絞り込みと同じ判定。False なら確実に1件も当たらない。
    """
    n = min(3, len(key))
    if n == 0:
        return False
    index = idx[("uni_index", "bi_index", "tri_index")[n - 1]]
    acc: Optional[Dict[int, int]] = None
    for g in {key[i : i + n] for i in range(len(key) - n + 1)}:
        a = index.get(g)
        if a is None:
            return False
        m = {a[i]: a[i + 1] for i in range(0, len(a), 2)}
        if acc is None:
            acc = m
        else:
            acc = {grp: v & m[grp] for grp, v in acc.items() if grp in m and v & m[grp]}
        if not acc:
            return False
    return bool(acc)


def export_site(
    conn: sqlite3.Connection, out_dir: str, aliases_path: str = ALIASES_PATH
) -> Dict[str, Any]:
    """静的サイトを out_dir へ書き出し、簡単な統計を返す。"""
    static_dir = os.path.join(out_dir, "static")
    idx_dir = os.path.join(static_dir, "idx")
    os.makedirs(idx_dir, exist_ok=True)
    # 前回の索引を消す（構成が変わっても古いファイルが残らないように）
    for f in os.listdir(idx_dir):
        p = os.path.join(idx_dir, f)
        if f.endswith((".json", ".json.gz")):
            os.remove(p)
        elif os.path.isdir(p) and f in ("uni", "bi", "tri", "v"):
            shutil.rmtree(p)

    for name in _ASSETS:
        shutil.copyfile(os.path.join(WEB_DIR, name), os.path.join(static_dir, name))

    with open(os.path.join(static_dir, "config.js"), "w", encoding="utf-8") as f:
        f.write(
            "// 自動生成: 静的サイト用の設定（このファイルがあると api.js は静的モードで動く）\n"
            "window.HOLOGLISH_INDEX_BASE = 'static/idx';\n"
        )

    def _dump(path: str, obj: Any) -> None:
        with open(path, "w", encoding="utf-8") as fp:
            # default=list: postings の array を書き出し時にだけ list 化する
            json.dump(obj, fp, ensure_ascii=False, separators=(",", ":"), default=list)

    def _dump_gz(path: str, obj: Any) -> None:
        # Pages の配信容量を生JSONの約1/3に抑える（モジュール先頭の設計コメント参照）。
        # mtime=0 で内容が同じなら再生成しても同一バイトになる。level 6 は 9 と
        # 圧縮率がほぼ同じで、数万ファイルの書き出し時間を大きく節約できる。
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=list)
        with gzip.GzipFile(path, "wb", compresslevel=6, mtime=0) as fp:
            fp.write(data.encode("utf-8"))

    # 本文は動画単位。候補になった動画だけを取得できるようにする。
    # 索引構築のストリーミング中にその場で書き出し、メモリへ溜め込まない。
    v_dir = os.path.join(idx_dir, "v")
    os.makedirs(v_dir, exist_ok=True)

    # 入力補完のサンプリング（全文リストを作らず、書き出しついでに間引いて拾う）
    total = conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0]
    stride = max(1, total // SAMPLE_MAX)
    sample_texts: List[str] = []
    seen = 0

    def _write_video(vid: str, payload: Dict[str, Any]) -> None:
        nonlocal seen
        _dump_gz(os.path.join(v_dir, f"{vid}.json.gz"), payload)
        for seg in payload["segs"]:
            if seen % stride == 0:
                sample_texts.append(seg[2])
            seen += 1

    idx = _build_index(conn, _write_video)

    _dump(os.path.join(idx_dir, "manifest.json"), idx["manifest"])

    # n-gram 索引はバケット分割して書き出す（検索時に必要なバケットだけ取得する）。
    # 分割数は manifest に入っている（データ量から決めた値）。
    man = idx["manifest"]
    bucket_stats: Dict[str, Dict[str, int]] = {}
    for sub in ("uni", "bi", "tri"):
        buckets = man[f"{sub}_buckets"]
        sub_dir = os.path.join(idx_dir, sub)
        os.makedirs(sub_dir, exist_ok=True)
        parts = _split_grams(idx[f"{sub}_index"], buckets)
        sizes = []
        for k in range(buckets):
            path = os.path.join(sub_dir, f"{k}.json.gz")
            _dump_gz(path, parts.get(k, {}))
            sizes.append(os.path.getsize(path))
        del parts
        sizes.sort()
        bucket_stats[sub] = {
            "buckets": buckets, "median_bytes": sizes[len(sizes) // 2], "max_bytes": sizes[-1],
        }
        # 見積もりが外れて膨らんでいないか、ビルドのログで追えるようにする
        print(f"  索引 {sub}: {buckets} バケット / 中央値 {sizes[len(sizes) // 2] // 1024}KB"
              f" / 最大 {sizes[-1] // 1024}KB（目標 {BUCKET_TARGET_BYTES // 1024}KB 以下）")

    # 入力補完の候補語彙。「何を検索できるか」が分からない状態を避けるため、
    # 実際に話されている言い回しだけを候補にする（選べば必ずヒットする）。
    suggestions = build_suggestions(sample_texts)

    # メンバーの愛称辞書（config/aliases.yaml）。実データで検査し直してから載せる。
    aliases, alias_report = build_alias_block(
        load_aliases(aliases_path), lambda k: may_occur(idx, k), suggestions["items"]
    )
    suggestions["aliases"] = aliases
    print(f"  愛称辞書: {len(aliases)} 人 / 展開先 {sum(len(a['n']) for a in aliases)} 語")
    for why, label in (("absent", "字幕に無い"), ("latin", "別の英単語の一部")):
        if alias_report[why]:
            print(f"    展開先から外した（{label}）: {', '.join(alias_report[why])}")
    if alias_report["dropped"]:
        print(f"    展開先が残らず載せなかった: {', '.join(alias_report['dropped'])}")
    _dump_gz(os.path.join(idx_dir, "suggest.json.gz"), suggestions)

    # 収集状況（ライバー別の完了/未収集）を Pages にも同梱し、安定URLで配信する。
    # （Google スプレッドシートの Apps Script はこの JSON を取得して自動更新する）
    from .coverage import build_coverage
    _dump(os.path.join(out_dir, "coverage.json"), build_coverage(conn))

    with open(os.path.join(WEB_DIR, "index.html"), "r", encoding="utf-8") as f:
        html = f.read()
    html = html.replace("/static/", "static/")
    with open(os.path.join(out_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)

    stats = idx["manifest"]["stats"]
    return {
        "out_dir": out_dir,
        "videos": stats["videos"],
        "segments": stats["segments"],
        "members": stats["members"],
        "shards": idx["manifest"]["videos"],  # 互換: 出力単位の数（動画数）
        "buckets": bucket_stats,
        "aliases": {"members": len(aliases), **alias_report},
    }
