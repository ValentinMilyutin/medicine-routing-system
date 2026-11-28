"""Infer document families and chronology from printed requisites, not filenames."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date
import re


_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_DATE = r"(?:[0-3]?\d[./][01]?\d[./]\d{4}|[12]\d{3}-[01]\d-[0-3]\d|[«\"]?[0-3]?\d[»\"]?\s+(?:" + "|".join(_MONTHS) + r")\s+\d{4})"
_NUMBER = r"\d{1,10}(?:\s*[-/‑–]\s*[а-яёa-z0-9]{1,12}){0,4}"
_NUM_MARK = r"(?:№|\bn(?:o\.?\s?)?|#)\s*"
_BETWEEN = r"\s*(?:г(?:ода|\.)?\s*)?[,;]?\s*"
_DATE_FIRST = rf"(?:от\s+)?(?P<day>{_DATE}){_BETWEEN}{_NUM_MARK}(?P<num>{_NUMBER})\b"
_NUM_FIRST = rf"{_NUM_MARK}(?P<num>{_NUMBER})\s+от\s+(?P<day>{_DATE})\b"
_REQUISITES = re.compile(rf"^(?:приказ\s*[:,]?\s*)?(?:{_DATE_FIRST})(?=$|\s|[.,;)»])", re.I)
_REQUISITES_REVERSE = re.compile(rf"^(?:приказ\s*[:,]?\s*)?(?:{_NUM_FIRST})(?=$|\s|[.,;)»])", re.I)
_HEADER = re.compile(r"^приказ(?:\b|$)", re.I)
_ISSUER_STEM = r"(?:министерств[оа]|минздрав[а]?|департамент[а]?|комитет[а]?|управлени[ея]|правительств[оа]|федеральн(?:ая|ой) служб[аы])\b"
_ISSUER = re.compile(rf"^{_ISSUER_STEM}", re.I)
_INLINE_ISSUER = re.compile(rf"^приказ\s+(?P<issuer>{_ISSUER_STEM}[^№#;]{{0,140}}?)\s+(?=от\s|№|#|\bN\s)", re.I)
_EDITION = re.compile(rf"\b(?:ред(?:акция|акции)?\.?\s+от|по\s+состоянию\s+на)\s+(?P<day>{_DATE})\b", re.I)
_FIRST_EDITION = re.compile(r"\bпервоначальн(?:ая|ой)\s+редакци(?:я|и)\b", re.I)
_AMENDMENT_TITLE = re.compile(r"^\s*[«\"“]?\s*о\s+внесении\s+изменени[йя]\b", re.I)
_RELATED = re.compile(r"\b(?:признать\s+(?:утратившим\s+силу|не\s+действующим)|"
                      r"внести\s+(?:следующие\s+)?изменения)\s+(?:в\s+)?приказ\b", re.I)
_REFERENCE = re.compile(rf"\bприказ(?:а)?\s+[^:;.№]{{0,150}}?\b{_DATE_FIRST}\b", re.I)


@dataclass(frozen=True)
class _Line:
    body: str
    unit: int
    review: bool


@dataclass
class _Edition:
    ident: str
    source_format: str
    key: tuple[date, str] | None
    header: _Line | None
    issuer: str
    day: date | None
    edition_line: _Line | None
    problem: str | None
    reference: tuple[tuple[date, str], _Line] | None
    amendment: bool

    def location(self, line: _Line) -> str:
        unit = "блок Word" if self.source_format == "docx" else "стр. PDF"
        review = " (распознано OCR; нужна сверка)" if line.review else ""
        return f"{self.ident}, {unit} {line.unit}{review}"

    def proof(self) -> str:
        if self.day is None or self.header is None:
            return self.ident
        line = self.edition_line or self.header
        return f"{self.location(line)}: {self.day:%d.%m.%Y} — «{line.body[:240]}»"


def _parse_date(raw: str) -> date | None:
    candidate = raw.lower().replace("«", "").replace("»", "").replace('"', "")
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", candidate):
            return date.fromisoformat(candidate)
        first, second, year = re.split(r"[./\s]+", candidate)
        month = int(second) if second.isdecimal() else _MONTHS.index(second) + 1
        return date(int(year), month, int(first))
    except (ValueError, IndexError):
        return None


def _key(match: re.Match) -> tuple[date, str] | None:
    issued = _parse_date(match["day"])
    number = re.sub(r"\s+", "", match["num"]).upper().replace("‑", "-").replace("–", "-")
    return (issued, number) if issued else None


def _lines(document: dict) -> list[_Line]:
    # Avoid treating names, file times, notes or tables of citations as primary metadata.
    result = []
    for page in document["pages"]:
        if page["status"] == "review":
            continue
        for block in page["blocks"]:
            if block["kind"] != "text":
                continue
            for line in block["text"].splitlines():
                normalized = " ".join(line.split())
                if not normalized:
                    continue
                result.append(_Line(normalized[:500], page["number"],
                                    page["status"] == "vision" or block.get("review", False)))
                if len(result) >= 420:
                    return result
    return result


def _read(document: dict) -> _Edition:
    lines = _lines(document)
    word = document.get("source_format") == "docx"
    top = [line for line in lines[:36] if line.unit <= (40 if word else 3)]
    amendment = document["kind"] == "amendment"
    edition = _Edition(document["id"], document.get("source_format", "pdf"),
                       None, None, "", None, None, None, None, amendment)
    header_index = next((i for i, line in enumerate(top) if _HEADER.match(line.body)), None)
    if header_index is None:
        edition.problem = "не найден заголовок с реквизитами приказа в извлечённом тексте"
        return edition
    issuer = next((line.body for line in reversed(top[:header_index]) if _ISSUER.match(line.body)), "")
    for i, line in enumerate(top[header_index:header_index + 7], header_index):
        # Requisites may wrap over two lines in a PDF, but never enter its preamble/body.
        if i > header_index and re.match(r"^(?:об?\s|приказываю\b)", line.body, re.I):
            break
        following = top[i + 1] if i + 1 < len(top) else None
        candidates = [line]
        if following is not None:
            candidates.append(_Line(f"{line.body} {following.body}", line.unit, line.review or following.review))
        for candidate in candidates:
            embedded = _INLINE_ISSUER.match(candidate.body)
            body = candidate.body[embedded.end():] if embedded else candidate.body
            match = _REQUISITES.match(body) or _REQUISITES_REVERSE.match(body)
            if match and (key := _key(match)):
                edition.key, edition.header = key, candidate
                if embedded and not issuer:
                    issuer = embedded["issuer"]
                break
        if edition.key is not None:
            break
    if edition.key is None:
        edition.problem = "в заголовке не распознаны номер и дата приказа"
        return edition
    issuer = re.sub(r"^министерства\b", "министерство", issuer.lower())
    issuer = re.sub(r"^минздрава?\b", "министерство здравоохранения", issuer)
    edition.issuer = " ".join(re.findall(r"[а-яёa-z0-9]+", issuer))
    # An explicit editorial date is different from the date of the original act.
    # Exclude titles of references/attachments later in the source.
    markers: dict[date, _Line] = {}
    for line in top[max(0, header_index - 3):header_index + 12]:
        if re.search(r"\bприказываю\b", line.body, re.I):
            break
        if _AMENDMENT_TITLE.match(line.body):
            edition.amendment = True
        if _FIRST_EDITION.search(line.body):
            markers[edition.key[0]] = line
        if (match := _EDITION.search(line.body)) and (day := _parse_date(match["day"])):
            markers[day] = line
    override = document.get("document_date")
    if not edition.amendment:
        if len(markers) > 1 or any(day < edition.key[0] for day in markers):
            edition.problem = "в шапке противоречивые даты редакции"
        elif markers and override and date.fromisoformat(override) not in markers:
            edition.problem = "дата из задания противоречит дате редакции в тексте"
        elif markers:
            edition.day, edition.edition_line = next(iter(markers.items()))
        elif override and date.fromisoformat(override) >= edition.key[0]:
            edition.day = date.fromisoformat(override)
            edition.edition_line = _Line("дата редакции указана в задании, не взята из текста",
                                         edition.header.unit, edition.header.review)
        elif override:
            edition.problem = "дата из задания раньше даты издания приказа"
    # Only follow an actual disposition, not an incidental citation or guess by subject.
    references = {}
    for i, line in enumerate(lines):
        following = lines[i + 1:i + 3]
        window = " ".join([line.body, *(part.body for part in following)])
        relation = _RELATED.search(window)
        if relation is None or relation.start() >= len(line.body):
            continue
        amend = relation[0].lower().startswith("внести")
        if amend != edition.amendment:
            continue
        reference_line = _Line(window, line.unit, line.review or any(part.review for part in following))
        matches = list(_REFERENCE.finditer(window, relation.start()))
        if len(matches) != 1:
            continue
        if (target := _key(matches[0])) and target[0] <= edition.key[0] and target != edition.key:
            references[target] = reference_line
    if len(references) == 1:
        edition.reference = next(iter(references.items()))
    elif len(references) > 1:
        edition.problem = edition.problem or "в тексте найдены ссылки на несколько разных базовых приказов"
    return edition


def infer_comparisons(documents: list[dict]) -> tuple[list[dict], dict]:
    """Return consecutive defensible pairs and source-cited reasons/uncertainty."""
    records = [_read(document) for document in documents]
    families = defaultdict(list)
    for item in records:
        if item.key and not item.amendment:
            families[item.key].append(item)
    pairs, reasons, notes = [], {}, []
    seen = set()
    for item in records:
        if item.problem:
            notes.append(f"{item.ident}: {item.problem}.")

    def add(before, after, mode, reason):
        pair = (before.ident, after.ident)
        if pair not in reasons:
            pairs.append({"before": before.ident, "after": after.ident, "mode": mode})
            reasons[pair] = reason
            seen.update(pair)

    for family in families.values():
        if len(family) < 2:
            continue
        if len({item.issuer for item in family if item.issuer}) > 1:
            notes.append(f"{', '.join(item.ident for item in family)}: совпадают дата и номер приказа, "
                         "но органы-издатели в шапке различаются; связь не подтверждена.")
            continue
        dates = defaultdict(list)
        for item in family:
            if item.day is not None and not item.problem:
                dates[item.day].append(item)
            elif not item.problem:
                notes.append(f"{item.ident}: есть дата издания приказа, но не установлена дата этой редакции.")
        for day, matching in dates.items():
            if len(matching) > 1:
                notes.append(f"{', '.join(item.ident for item in matching)}: совпадает дата редакции "
                             f"{day:%d.%m.%Y}; порядок между ними не установлен.")
        ordered = [matching[0] for _, matching in sorted(dates.items()) if len(matching) == 1]
        for before, after in zip(ordered, ordered[1:]):
            add(before, after, "revision",
                f"Совпадают реквизиты базового приказа от {before.key[0]:%d.%m.%Y} № {before.key[1]}. "
                f"По датам редакций: до — {before.proof()}; после — {after.proof()}.")
        if len(ordered) > 1:
            newest = ordered[-1]
            if len(ordered) == len(family):
                notes.append(f"Самая поздняя из загруженных редакций приказа № {newest.key[1]}: "
                             f"{newest.proof()}. Это не подтверждение, что она действует.")

    for after in records:
        if after.reference is None or after.problem:
            continue
        key, line = after.reference
        candidates = [candidate for candidate in families.get(key, ()) if not candidate.problem]
        if len(candidates) != 1:
            notes.append(f"{after.ident}: по явной ссылке в тексте не найден единственный базовый файл в подборке.")
            continue
        before = candidates[0]
        if before.day is not None and before.day >= after.key[0]:
            notes.append(f"{before.ident} и {after.ident}: дата первой редакции не предшествует дате связанного акта.")
            continue
        # The comparison engine expects the inferred amendment role instead of the upload default.
        if after.amendment:
            next(document for document in documents if document["id"] == after.ident)["kind"] = "amendment"
        relation = ("содержит указание внести изменения в базовый приказ" if after.amendment
                    else "содержит указание о признании предыдущего приказа утратившим силу")
        add(before, after, "amendment" if after.amendment else "revision",
            f"{after.ident} {relation} от {key[0]:%d.%m.%Y} № {key[1]}. "
            f"Основание: {after.location(line)} — «{line.body[:300]}».")
    for item in records:
        if item.ident not in seen and not any(note.startswith(f"{item.ident}:") for note in notes):
            notes.append(f"{item.ident}: надёжно связанная и хронологически упорядоченная пара не найдена.")
    return pairs, {"notes": notes, "reasons": reasons,
                   "requires_review": len(seen) < len(records)}
