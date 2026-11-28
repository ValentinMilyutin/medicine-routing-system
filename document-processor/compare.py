"""Compare only explicitly selected documents, without inferring legal effect."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
import re


_NUMBERS = re.compile(r"[+−-]?\d+(?:[.,]\d+)?")
_MAX_MATCH_CANDIDATES = 500_000


def _normalized(text: str) -> str:
    # Do not fold case, punctuation, digits, units, or non-whitespace characters.
    return " ".join(text.split())


@dataclass(frozen=True)
class _Fragment:
    page: int
    kind: str
    values: tuple[str, ...]

    @property
    def literal(self) -> tuple[str, tuple[str, ...]]:
        return self.kind, tuple(map(_normalized, self.values))

    @property
    def quote(self) -> str:
        return self.values[0] if self.kind == "text" else " | ".join(self.values)

    @property
    def identity(self) -> tuple[str, str] | None:
        """A stable label for an isolated, unambiguously paired replacement."""
        parts = self.literal[1]
        first = parts[0]
        if self.kind == "table":
            return ("table", first) if len(parts) > 1 and first else None
        label, sep, value = first.partition(":")
        if sep and value.strip() and any(char.isalpha() for char in label):
            return "label", label.strip()
        template, count = _NUMBERS.subn("<число>", first)
        if count and any(char.isalpha() for char in _NUMBERS.sub("", first)):
            return "numeric", template
        return None


def _extract(document: dict) -> tuple[list[_Fragment], list[tuple[int, str]]]:
    fragments, issues = [], []
    for page in document["pages"]:
        number = page["number"]
        unread = page["status"] == "review"
        uncertain = any(block.get("review", False) for block in page["blocks"])
        image_only = any(block["kind"] == "image" and not block.get("reference_only", False) for block in page["blocks"])
        reasons = []
        if unread or uncertain:
            reasons.append("единица источника или отдельный фрагмент требуют сверки с оригиналом")
        elif page["status"] == "vision":
            reasons.append("машинная транскрипция не проверена по оригиналу")
        if image_only:
            reasons.append("графическое содержимое не сопоставлялось автоматически")
        if reasons:
            issues.append((number, "; ".join(reasons).capitalize() + "."))
        # A full-page review fallback is not evidence about what was or was not printed.
        if unread:
            continue
        for block in page["blocks"]:
            if block["kind"] == "text":
                fragments.extend(
                    _Fragment(number, "text", (line.strip(),))
                    for line in block["text"].splitlines() if _normalized(line)
                )
            elif block["kind"] == "table":
                fragments.extend(
                    _Fragment(number, "table", tuple(row))
                    for row in block["rows"] if any(map(_normalized, row))
                )
    return fragments, issues


def _change(
    change_type: str,
    category: str,
    before: _Fragment | None = None,
    after: _Fragment | None = None,
    *,
    before_page: int | None = None,
    after_page: int | None = None,
    note: str = "",
) -> dict:
    return {
        "type": change_type,
        "category": category,
        "before": before.quote if before else "",
        "after": after.quote if after else "",
        "before_page": before.page if before else before_page,
        "after_page": after.page if after else after_page,
        "note": note,
    }


def _alignment_keys(before: list[_Fragment], after: list[_Fragment]) -> tuple[list, list]:
    old_ids = Counter(fragment.identity for fragment in before)
    new_ids = Counter(fragment.identity for fragment in after)

    def key(fragment: _Fragment) -> tuple:
        identity = fragment.identity
        if identity is not None and old_ids[identity] == new_ids[identity] == 1:
            return "identity", identity
        return "literal", fragment.literal

    return [key(fragment) for fragment in before], [key(fragment) for fragment in after]


def _paired_change(old: _Fragment, new: _Fragment, partial: bool) -> dict:
    if old.kind == "table" and len(old.values) != len(new.values):
        return _change(
            "review", "Строка таблицы", old, new,
            note="Количество ячеек различается. Сверьте структуру таблиц в указанных местах оригиналов.",
        )
    category = "Строка таблицы" if old.kind == "table" else "Текст"
    if partial:
        return _change("review", category, old, new, note="Сопоставление предварительное: есть фрагменты для сверки.")
    if old.kind == "table":
        columns = [str(i) for i, (a, b) in enumerate(zip(old.values, new.values), 1) if _normalized(a) != _normalized(b)]
        note = "Изменившиеся ячейки по порядку слева направо: " + ", ".join(columns) + "."
    else:
        note = "Фрагменты сопоставлены по уникальной устойчивой части строки."
    return _change("changed", category, old, new, note=note)


def _content_ignoring_text_wrap(fragments: list[_Fragment]) -> list:
    # Native PDF lines are often only visual breaks. Join adjacent text fragments
    # for the no-difference case, never join table cells or cross a table row.
    content, words = [], []
    for fragment in fragments:
        if fragment.kind == "text":
            words.extend(fragment.values[0].split())
            continue
        if words:
            content.append(("text", " ".join(words)))
            words.clear()
        content.append(fragment.literal)
    if words:
        content.append(("text", " ".join(words)))
    return content


def _revision_changes(before: list[_Fragment], after: list[_Fragment], partial: bool) -> list[dict]:
    if not before or not after:
        return [_change("review", "Полнота сравнения", note="В одной или обеих версиях нет сопоставимого текста или таблиц.")]
    if _content_ignoring_text_wrap(before) == _content_ignoring_text_wrap(after):
        return []

    old_keys, new_keys = _alignment_keys(before, after)
    old_count, new_count = Counter(old_keys), Counter(new_keys)
    if sum(count * new_count[key] for key, count in old_count.items()) > _MAX_MATCH_CANDIDATES:
        return [_change("review", "Повторяющиеся фрагменты", note="Слишком много однотипных строк для надёжного автоматического сопоставления.")]

    matcher = SequenceMatcher(None, old_keys, new_keys, autojunk=False)
    changes = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            for old, new in zip(before[i1:i2], after[j1:j2]):
                if old.literal != new.literal:
                    changes.append(_paired_change(old, new, partial))
            continue

        def unmatched(item: _Fragment, key: tuple, *, from_before: bool) -> dict:
            category = "Строка таблицы" if item.kind == "table" else "Текст"
            present_in_both = old_count[key] and new_count[key]
            repeated = old_count[key] > 1 or new_count[key] > 1
            side = {"before": item} if from_before else {"after": item}
            if partial:
                note = "Фрагмент не сопоставлен при неполной проверке оригиналов. Добавление или удаление не установлено."
            elif present_in_both:
                note = "Похожий фрагмент встречается в обеих версиях. Проверьте его положение или повторения."
            elif repeated:
                note = "Одинаковые фрагменты повторяются; их положение требует сверки."
            elif tag == "replace":
                note = "Нет однозначной пары в соседней версии. Проверьте, относится ли фрагмент к замене."
            else:
                return _change("removed" if from_before else "added", category, **side)
            return _change("review", category, **side, note=note)

        changes.extend(unmatched(before[i], old_keys[i], from_before=True) for i in range(i1, i2))
        changes.extend(unmatched(after[j], new_keys[j], from_before=False) for j in range(j1, j2))
    return changes


def compare_documents(documents: list[dict], pairs: list[dict]) -> list[dict]:
    """Return page-cited differences for declared pairs; input order is not chronology."""
    by_id = {document["id"]: document for document in documents}
    extracted = {}
    results = []
    for pair in pairs:
        mode = pair["mode"]
        old_id, new_id = pair["before"], pair["after"]
        if old_id == new_id or old_id not in by_id or new_id not in by_id:
            raise ValueError("Для сравнения укажите два разных документа из этого пакета.")
        if mode not in {"revision", "amendment"}:
            raise ValueError(f"Неподдерживаемый режим сравнения: {mode!r}.")
        if by_id[old_id]["kind"] != "revision" or by_id[new_id]["kind"] != mode:
            raise ValueError("Вид документов не соответствует выбранному режиму сравнения.")
        for ident in (old_id, new_id):
            if ident not in extracted:
                extracted[ident] = _extract(by_id[ident])
        before, old_issues = extracted[old_id]
        after, new_issues = extracted[new_id]
        changes = [
            _change("review", "Сверка оригинала", before_page=page, note=reason)
            for page, reason in old_issues
        ] + [
            _change("review", "Сверка оригинала", after_page=page, note=reason)
            for page, reason in new_issues
        ]
        if mode == "amendment":
            notes = ["Второй файл указан как акт о внесении изменений. Его текст приведён для сверки; автоматическая консолидация, добавления и удаления не устанавливались."]
            changes.extend(
                _change("review", "Текст акта о внесении изменений", after=fragment)
                for fragment in after
            )
        else:
            notes = ["Сопоставлены извлечённые текстовые строки и строки таблиц. Если изменились только переносы текста, различие не отмечается. Отсутствие различий не подтверждает тождество оригиналов или их правовой статус."]
            changes.extend(_revision_changes(before, after, bool(old_issues or new_issues)))
        results.append({
            "before": old_id,
            "after": new_id,
            "mode": mode,
            "status": "requires_review" if mode == "amendment" or any(change["type"] == "review" for change in changes) else "complete",
            "changes": changes,
            "notes": notes,
        })
    return results
