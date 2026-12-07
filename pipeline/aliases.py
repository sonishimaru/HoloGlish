"""メンバーの愛称辞書（config/aliases.yaml）を読み、静的サイトへ載せる形にする。

自動字幕は正式名をほとんど書かず、配信中は愛称で呼ぶ（白上フブキ 3本 / フブキ 1,485本、
星街すいせい 86本 / すいちゃん 8,960本）。名前・愛称のどれで検索しても、ほかの呼び方の
場面も探せるように、書き出し時に辞書を検査して suggest.json の ``aliases`` に入れる。
クライアント（web/api.js）は「愛称も探す」が ON のとき、語がどれかの呼び方に一致したら
そのメンバーの names を OR で加える。

収集（pipeline/run.py）は channels.yaml しか読まない。このファイルを編集しても
収集の動きは変わらない。
"""

from __future__ import annotations

import os
import re
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .normalize import normalize

ALIASES_PATH = os.path.join(os.path.dirname(__file__), os.pardir, "config", "aliases.yaml")
CHANNELS_PATH = os.path.join(os.path.dirname(__file__), os.pardir, "config", "channels.yaml")

MIN_ALIAS_LEN = 2  # 1文字（「そ」「ぺ」）は展開の起点にも先にもしない
_LATIN = re.compile(r"^[0-9a-z]+$")


def _yaml_load(path: str) -> Any:
    import yaml

    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _as_list(v: Any, where: str) -> List[str]:
    if v is None:
        return []
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        raise ValueError(f"{where}: 文字列のリストで書いてください: {v!r}")
    return v


def load_aliases(
    path: str = ALIASES_PATH,
    channels: Optional[Iterable[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """辞書を読み、検査して ``[{member, display, names, triggers}]`` を返す。

    - member は channels.yaml に載っていること（打ち間違いで黙って効かないのを防ぐ）。
    - channels.yaml の name_ja（正式名）を triggers に加える（空白を含む表記は
      検索側で語が分かれるので加えない）。
    - 正規化した形が2文字未満の呼び方、別のメンバーと重なる呼び方は誤り。
    - 同じメンバーの中での重複は黙ってまとめる（names を優先）。

    ファイルが無ければ空リスト（辞書無しでも書き出しは続ける）。
    """
    if not os.path.exists(path):
        return []
    if channels is None:
        channels = (_yaml_load(CHANNELS_PATH) or {}).get("channels", [])
    by_member = {c["member"]: c for c in channels}

    data = _yaml_load(path) or {}
    groups: List[Dict[str, Any]] = []
    owner: Dict[str, str] = {}  # 正規化した呼び方 → member
    for i, ent in enumerate(data.get("aliases") or []):
        member = (ent or {}).get("member")
        where = f"aliases[{i}] ({member})"
        if member not in by_member:
            raise ValueError(f"{where}: channels.yaml に無い member です")
        ch = by_member[member]
        display = ch.get("name_ja") or member

        names: List[str] = []
        triggers: List[str] = []
        seen: set = set()
        official = [ch["name_ja"]] if ch.get("name_ja") and not re.search(r"\s", ch["name_ja"]) else []
        for kind, items in (
            ("names", _as_list(ent.get("names"), f"{where}.names")),
            ("triggers", _as_list(ent.get("triggers"), f"{where}.triggers") + official),
        ):
            for a in items:
                k = normalize(a)
                if len(k) < MIN_ALIAS_LEN:
                    raise ValueError(f"{where}: 短すぎる呼び方です: {a!r}")
                if k in seen:
                    continue
                if owner.get(k, member) != member:
                    raise ValueError(f"{where}: {a!r} は {owner[k]} の呼び方と重なります")
                owner[k] = member
                seen.add(k)
                (names if kind == "names" else triggers).append(a)
        groups.append({"member": member, "display": display, "names": names, "triggers": triggers})
    return groups


def latin_polluters(key: str, latin_counts: Dict[str, int], own_keys: Iterable[str]) -> int:
    """英字の呼び方 ``key`` を途中に含む「別の英単語」の出現数の合計。

    検索は部分一致なので、ame は game・name、ina は finally も当ててしまう。
    同じメンバーの呼び方を含む語（fuwamoco ⊃ fuwa）は別の語に数えない。
    """
    own = [k for k in own_keys if k != key]
    return sum(
        n for w, n in latin_counts.items()
        if w != key and key in w and not any(o in w for o in own)
    )


def build_alias_block(
    groups: List[Dict[str, Any]],
    may_occur: Callable[[str], bool],
    vocab_items: Iterable[Dict[str, Any]] = (),
) -> Tuple[List[Dict[str, Any]], Dict[str, List[str]]]:
    """静的サイトに載せる ``[{"m": 表示名, "n": [names], "t": [triggers]}]`` を作る。

    書き出し時に実データで検査し直し、展開先として役に立たない names を triggers へ
    格下げする（起点としては残す）:

    - ``absent``: 字幕に一度も出てこない（索引の n-gram が揃わない）。展開しても
      索引バケットを余計に取るだけ。
    - ``latin``: 英字の呼び方が、それ自体より多く使われる別の英単語の一部になっている
      （ame ⊂ game）。展開すると別の語の場面が大量に混じる。

    names が1つも残らないメンバーは載せない（広げる先が無い）。
    戻り値の2つ目は格下げ・除外の記録（ビルドのログ用）。
    """
    latin_counts = {
        normalize(it["t"]): int(it.get("n") or 0)
        for it in vocab_items if _LATIN.match(normalize(it["t"]))
    }
    report: Dict[str, List[str]] = {"absent": [], "latin": [], "dropped": []}
    block: List[Dict[str, Any]] = []
    for g in groups:
        keys = [normalize(a) for a in g["names"] + g["triggers"]]
        names, triggers = [], list(g["triggers"])
        for a in g["names"]:
            k = normalize(a)
            if not may_occur(k):
                report["absent"].append(a)
                triggers.append(a)
            elif _LATIN.match(k) and latin_polluters(k, latin_counts, keys) > latin_counts.get(k, 0):
                report["latin"].append(a)
                triggers.append(a)
            else:
                names.append(a)
        if not names:
            report["dropped"].append(g["display"])
            continue
        block.append({"m": g["display"], "n": names, "t": triggers})
    return block, report
