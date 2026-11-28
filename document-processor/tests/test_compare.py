import unittest

from compare import compare_documents


def text(value, *, review=False):
    return {"kind": "text", "text": value, "rows": [], "image_path": None, "review": review, "note": ""}


def table(*rows):
    return {"kind": "table", "text": "", "rows": [list(row) for row in rows], "image_path": None, "review": False, "note": ""}


def page(number, *blocks, status="native"):
    return {"number": number, "status": status, "blocks": list(blocks), "notes": []}


def doc(ident, *pages, kind="revision"):
    return {"id": ident, "filename": ident + ".pdf", "label": ident, "kind": kind, "source_url": None, "sha256": "", "pages": list(pages)}


def pair(*, mode="revision"):
    return {"before": "D01", "after": "D02", "mode": mode}


class CompareTests(unittest.TestCase):
    def test_exact_numeric_change_preserves_sign_and_decimal(self):
        old = doc("D01", page(1, text("Маршрут A\nИнтервал −0,35 мин\nПримечание")))
        new = doc("D02", page(3, text("Маршрут A\nИнтервал +0,315 мин\nПримечание")))
        result, = compare_documents([old, new], [pair()])
        change, = result["changes"]
        self.assertEqual(result["status"], "complete")
        self.assertEqual((change["type"], change["before"], change["after"]), ("changed", "Интервал −0,35 мин", "Интервал +0,315 мин"))
        self.assertEqual((change["before_page"], change["after_page"]), (1, 3))

    def test_table_row_reports_changed_column_and_original_values(self):
        old = doc("D01", page(1, table(("Участок", "Адрес", "Код"), ("Северный", "Склад 12", "0001"))))
        new = doc("D02", page(2, table(("Участок", "Адрес", "Код"), ("Северный", "Склад 13", "0001"))))
        result, = compare_documents([old, new], [pair()])
        change, = result["changes"]
        self.assertEqual(change["type"], "changed")
        self.assertEqual(change["category"], "Строка таблицы")
        self.assertEqual(change["before"], "Северный | Склад 12 | 0001")
        self.assertIn("2.", change["note"])

    def test_table_row_width_changes_require_review(self):
        old = doc("D01", page(1, table(("Северный", "Склад 12"))))
        new = doc("D02", page(1, table(("Северный", "Склад 12", "0001"))))
        result, = compare_documents([old, new], [pair()])
        self.assertEqual(result["status"], "requires_review")
        self.assertEqual([change["type"] for change in result["changes"]], ["review"])

    def test_whitespace_not_a_change_but_case_is(self):
        old = doc("D01", page(1, text("Адрес:  ул.  Северная")))
        same = doc("D02", page(2, text("Адрес:\u00a0ул.\tСеверная")))
        changed = doc("D02", page(2, text("Адрес: ул. северная")))
        self.assertEqual(compare_documents([old, same], [pair()])[0]["changes"], [])
        self.assertEqual(compare_documents([old, changed], [pair()])[0]["changes"][0]["type"], "changed")

    def test_only_text_wrap_or_pagination_does_not_count_as_a_difference(self):
        old = doc("D01", page(1, text("Начало\nАдрес: ул. Северная, дом 1\nКонец")))
        new = doc("D02", page(1, text("Начало\nАдрес: ул. Северная,")), page(2, text("дом 1\nКонец")))
        result, = compare_documents([old, new], [pair()])
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["changes"], [])

    def test_complete_text_addition_and_removal_between_anchors(self):
        old = doc("D01", page(1, text("Начало\nЛишняя строка\nСередина\nОкончание")))
        new = doc("D02", page(2, text("Начало\nСередина\nНовая строка\nОкончание")))
        result, = compare_documents([old, new], [pair()])
        self.assertEqual(result["status"], "complete")
        self.assertEqual([change["type"] for change in result["changes"]], ["removed", "added"])

    def test_partial_after_does_not_imply_deletion(self):
        old = doc("D01", page(1, text("Начало")), page(2, text("Не считать удалённым")))
        new = doc("D02", page(1, text("Начало")), page(2, text("Не считать добавленным"), status="review"))
        result, = compare_documents([old, new], [pair()])
        self.assertEqual(result["status"], "requires_review")
        self.assertTrue(all(change["type"] == "review" for change in result["changes"]))
        self.assertEqual(result["changes"][0]["after_page"], 2)
        self.assertTrue(any(change["before"] == "Не считать удалённым" for change in result["changes"]))
        self.assertFalse(any(change["after"] == "Не считать добавленным" for change in result["changes"]))

    def test_visual_difference_is_not_asserted(self):
        image = {"kind": "image", "review": False}
        old = doc("D01", page(1, text("Начало"), image))
        new = doc("D02", page(1, text("Начало"), image))
        result, = compare_documents([old, new], [pair()])
        self.assertEqual(result["status"], "requires_review")
        self.assertEqual([change["type"] for change in result["changes"]], ["review", "review"])

    def test_uncertain_fragments_are_not_reported_as_confirmed_changes(self):
        old = doc("D01", page(1, text("Адрес: дом 1")))
        new = doc("D02", page(1, text("Адрес: дом 2", review=True), status="vision"))
        result, = compare_documents([old, new], [pair()])
        self.assertEqual(result["status"], "requires_review")
        self.assertTrue(all(change["type"] == "review" for change in result["changes"]))

    def test_duplicate_multiplicity_and_adjacent_replacement_are_ambiguous(self):
        old = doc("D01", page(1, text("Введение\nОтметка\nОтметка\nСередина\nСеверный пункт\nКонец")))
        new = doc("D02", page(2, text("Введение\nОтметка\nСередина\nЗападный пункт\nКонец")))
        result, = compare_documents([old, new], [pair()])
        self.assertEqual(result["status"], "requires_review")
        self.assertEqual(len(result["changes"]), 3)
        self.assertTrue(all(change["type"] == "review" for change in result["changes"]))

    def test_amendment_is_never_treated_as_a_truncated_revision(self):
        old = doc("D01", page(1, text("Весь текст основной версии")))
        new = doc("D02", page(3, text("Пункт 3 изложить в новой редакции")), kind="amendment")
        result, = compare_documents([old, new], [pair(mode="amendment")])
        change, = result["changes"]
        self.assertEqual(result["status"], "requires_review")
        self.assertEqual(change["type"], "review")
        self.assertEqual((change["before"], change["after_page"]), ("", 3))
        with self.assertRaises(ValueError):
            compare_documents([old, new], [pair()])

    def test_only_declared_pairs_are_compared(self):
        self.assertEqual(compare_documents([doc("D01"), doc("D02")], []), [])
        with self.assertRaises(ValueError):
            compare_documents([doc("D01")], [pair()])


if __name__ == "__main__":
    unittest.main()
