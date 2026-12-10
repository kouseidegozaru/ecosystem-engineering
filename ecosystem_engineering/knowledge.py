"""デモ用の知識源（モック製品ドキュメント）と、それを読む SourceReader。

対応章：設計書 14（最小構成の具体例）の題材「製品仕様に関する問い合わせ」。
実在の製品・外部サービスではなく、評価を決定的にするための固定コーパス。

* 調査エージェントは既定で official_docs / release_notes のみを読む（制約つきの情報源）。
* 検証エージェントは全種別を独立に再観測し、食い違い（期限切れの旧FAQ等）を検出する。
"""
from __future__ import annotations

from dataclasses import dataclass

from .runtime import day


@dataclass(frozen=True)
class Entry:
    product: str
    attribute: str
    value: str
    sentence: str  # 文書本文に含まれる引用文


@dataclass(frozen=True)
class Document:
    source_id: str
    title: str
    kind: str  # official_docs / release_notes / faq
    entries: tuple[Entry, ...]
    observed_at: float
    valid_until: float
    primary: bool  # 一次情報源か

    @property
    def text(self) -> str:
        return "".join(e.sentence for e in self.entries)


PRODUCTS = ("AquaPure Mini", "AquaPure X", "SolarTab S2")  # 長い名前を先に判定する必要はない（相互に部分一致しない）

ATTRIBUTE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "version": ("最新版", "バージョン", "version"),
    "os": ("対応OS", "OS"),
    "warranty": ("保証",),
    "capacity": ("ろ過容量", "容量"),
    "battery": ("バッテリー", "電池"),
}
ATTRIBUTE_LABELS = {"version": "最新版", "os": "対応OS", "warranty": "保証期間", "capacity": "ろ過容量", "battery": "バッテリー"}


def _e(product: str, attribute: str, value: str, sentence: str) -> Entry:
    assert value in sentence, (value, sentence)
    return Entry(product, attribute, value, sentence)


def _corpus() -> tuple[Document, ...]:
    X, M, S = "AquaPure X", "AquaPure Mini", "SolarTab S2"
    return (
        Document("src-x-spec", "AquaPure X 製品仕様書", "official_docs", (
            _e(X, "version", "4.2", "AquaPure Xの最新版は4.2です。"),
            _e(X, "os", "LinuxとWindows", "AquaPure Xの対応OSはLinuxとWindowsです。"),
            _e(X, "warranty", "2年", "AquaPure Xの保証期間は2年です。"),
            _e(X, "capacity", "500リットル", "AquaPure Xのろ過容量は1日あたり500リットルです。"),
        ), day(-5), day(85), True),
        Document("src-x-datasheet", "AquaPure X データシート", "official_docs", (
            _e(X, "capacity", "450リットル", "AquaPure Xのろ過容量は1日あたり450リットルです。"),
        ), day(-5), day(85), True),
        Document("src-x-release", "AquaPure X リリースノート", "release_notes", (
            _e(X, "version", "4.2", "2026年11月、AquaPure Xの最新版は4.2になりました。"),
        ), day(-20), day(70), True),
        Document("src-x-faq-old", "AquaPure X 旧FAQ", "faq", (
            _e(X, "warranty", "1年", "AquaPure Xの保証期間は1年です。"),
        ), day(-400), day(-35), False),  # 期限切れ。調査は読まないが、検証は再観測で検出する
        Document("src-mini-spec", "AquaPure Mini 製品仕様書", "official_docs", (
            _e(M, "version", "2.0", "AquaPure Miniの最新版は2.0です。"),
            _e(M, "os", "Linux", "AquaPure Miniの対応OSはLinuxです。"),
            _e(M, "warranty", "1年", "AquaPure Miniの保証期間は1年です。"),
        ), day(-8), day(82), True),
        Document("src-mini-release", "AquaPure Mini リリースノート", "release_notes", (
            _e(M, "version", "2.0", "AquaPure Miniは2.0に更新されました。"),
        ), day(-15), day(75), True),
        Document("src-s2-spec", "SolarTab S2 製品仕様書", "official_docs", (
            _e(S, "battery", "12時間", "SolarTab S2のバッテリー持続時間は12時間です。"),
            _e(S, "os", "Android", "SolarTab S2の対応OSはAndroidです。"),
            _e(S, "warranty", "2年", "SolarTab S2の保証期間は2年です。"),
        ), day(-3), day(87), True),
    )


class SourceReader:
    """情報源の読み取り（Query相当・副作用なし）。"""

    DEFAULT_KINDS = ("official_docs", "release_notes")

    def __init__(self, documents: tuple[Document, ...] | None = None) -> None:
        self._docs = {d.source_id: d for d in (documents or _corpus())}

    def get(self, source_id: str) -> Document | None:
        return self._docs.get(source_id)

    def documents(self) -> tuple[Document, ...]:
        return tuple(self._docs.values())

    def search(self, product: str, attribute: str, kinds: tuple[str, ...] | None = None) -> list[tuple[Document, Entry]]:
        kinds = kinds or self.DEFAULT_KINDS
        return [
            (d, e) for d in self._docs.values() if d.kind in kinds
            for e in d.entries if e.product == product and e.attribute == attribute
        ]

    def entries_for(self, product: str, attribute: str) -> list[tuple[Document, Entry]]:
        """全種別を対象にした再観測（検証用）。"""
        return self.search(product, attribute, tuple({d.kind for d in self._docs.values()}))
