"""メンバーの愛称辞書（config/aliases.yaml → suggest.json の aliases）のテスト。"""

import gzip
import json
import os

import pytest

from pipeline import aliases, db, export_static
from pipeline.normalize import normalize

CHANNELS = [
    {"member": "Usada Pekora", "name_ja": "兎田ぺこら"},
    {"member": "Sakura Miko", "name_ja": "さくらみこ"},
    {"member": "Gawr Gura"},  # 日本語名が無い（EN）
    {"member": "Akai Haato", "name_ja": "赤井 はあと"},  # 空白を含む表記
]


def _write(tmp_path, body):
    p = tmp_path / "aliases.yaml"
    p.write_text(body, encoding="utf-8")
    return str(p)


def test_real_dictionary_is_valid():
    """リポジトリの辞書が検査を通る（member の打ち間違い・呼び方の重なりが無い）。"""
    groups = aliases.load_aliases()
    assert len(groups) >= 60
    by_member = {g["member"]: g for g in groups}
    sui = by_member["Hoshimachi Suisei"]
    assert "すいちゃん" in sui["names"]
    assert "星街すいせい" in sui["triggers"]  # 正式名は自動で起点に加わる
    # 普通の言葉と重なる呼び方は起点だけ（広げる先にしない）
    assert "ぼたん" in by_member["Shishiro Botan"]["triggers"]
    assert "ame" in by_member["Watson Amelia"]["triggers"]


def test_official_name_becomes_trigger(tmp_path):
    path = _write(tmp_path, """
aliases:
  - member: Usada Pekora
    names: [ぺこら]
  - member: Gawr Gura
    names: [gura]
  - member: Akai Haato
    names: [はあちゃま]
""")
    groups = {g["member"]: g for g in aliases.load_aliases(path, CHANNELS)}
    assert groups["Usada Pekora"] == {
        "member": "Usada Pekora", "display": "兎田ぺこら", "names": ["ぺこら"], "triggers": ["兎田ぺこら"],
    }
    assert groups["Gawr Gura"]["display"] == "Gawr Gura"
    assert groups["Gawr Gura"]["triggers"] == []
    # 空白を含む正式名は検索側で語が分かれるので起点にしない
    assert groups["Akai Haato"]["triggers"] == []


def test_duplicates_within_a_member_are_merged(tmp_path):
    path = _write(tmp_path, """
aliases:
  - member: Usada Pekora
    names: [ぺこら, ペコラ]
    triggers: [ぺこら, 兎田ぺこら]
""")
    (g,) = aliases.load_aliases(path, CHANNELS)
    assert g["names"] == ["ぺこら"]         # カタカナはひらがなに畳むので同じ呼び方
    assert g["triggers"] == ["兎田ぺこら"]  # names にある呼び方は起点に重ねない


@pytest.mark.parametrize("body, msg", [
    ("- member: Usada Pekra\n    names: [ぺこら]", "channels.yaml に無い"),
    ("- member: Usada Pekora\n    names: [ぺ]", "短すぎる"),
    ("- member: Usada Pekora\n    names: ぺこら", "リスト"),
    ("- member: Usada Pekora\n    names: [みこ]\n  - member: Sakura Miko\n    names: [ミコ]", "重なります"),
])
def test_invalid_dictionary_stops_the_build(tmp_path, body, msg):
    path = _write(tmp_path, "aliases:\n  " + body + "\n")
    with pytest.raises(ValueError, match=msg):
        aliases.load_aliases(path, CHANNELS)


def test_missing_dictionary_is_empty(tmp_path):
    assert aliases.load_aliases(str(tmp_path / "none.yaml"), CHANNELS) == []


def test_block_demotes_absent_and_polluted_names():
    groups = [
        {"member": "A", "display": "アメ", "names": ["amelia", "ame", "あめちゃん"], "triggers": ["x1"]},
        {"member": "B", "display": "ビー", "names": ["いない"], "triggers": ["x2"]},
        {"member": "C", "display": "シー", "names": ["fuwa", "fuwamoco"], "triggers": []},
    ]
    present = {"amelia", "ame", "fuwa", "fuwamoco"}
    vocab = [
        {"t": "game", "n": 400}, {"t": "name", "n": 100}, {"t": "ame", "n": 20},
        {"t": "fuwamoco", "n": 50}, {"t": "fuwa", "n": 5},
    ]
    block, report = aliases.build_alias_block(groups, lambda k: k in present, vocab)
    assert block == [
        {"m": "アメ", "n": ["amelia"], "t": ["x1", "ame", "あめちゃん"]},
        # 同じメンバーの呼び方を含む語（fuwamoco ⊃ fuwa）は「別の語」に数えない
        {"m": "シー", "n": ["fuwa", "fuwamoco"], "t": []},
    ]
    assert report == {"absent": ["あめちゃん", "いない"], "latin": ["ame"], "dropped": ["ビー"]}


def test_may_occur_follows_the_index(conn):
    idx = export_static.build_index_files(conn)
    assert export_static.may_occur(idx, normalize("ゲーム"))
    assert export_static.may_occur(idx, normalize("ぺこ"))       # 2文字は bi 索引
    assert export_static.may_occur(idx, "h")                     # 1文字は uni 索引
    assert not export_static.may_occur(idx, normalize("ぺこら"))
    # 各 n-gram はあっても、同じ動画に揃わなければ当たらない
    # （「こ今日」は ぺこら の動画 / 「今日の」は みこ の動画にだけある）
    assert export_static.may_occur(idx, "こ今日") and export_static.may_occur(idx, "今日の")
    assert not export_static.may_occur(idx, "こ今日の")
    assert not export_static.may_occur(idx, "")


def test_export_writes_checked_aliases(built_db, tmp_path):
    path = _write(tmp_path, """
aliases:
  - member: Usada Pekora
    names: [ぺこ, ぺこーら]
    triggers: [うさだ]
  - member: Sakura Miko
    names: [みこち]
""")
    out = str(tmp_path / "site")
    conn = db.connect(built_db)
    info = export_static.export_site(conn, out, aliases_path=path)
    conn.close()
    with gzip.open(os.path.join(out, "static", "idx", "suggest.json.gz"), "rt", encoding="utf-8") as f:
        data = json.load(f)
    # 字幕に無い呼び方は広げる先から外し、起点にだけ残す。広げる先が残らない人は載せない
    assert data["aliases"] == [{"m": "兎田ぺこら", "n": ["ぺこ"], "t": ["うさだ", "兎田ぺこら", "ぺこーら"]}]
    assert info["aliases"]["dropped"] == ["さくらみこ"]
