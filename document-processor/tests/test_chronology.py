import unittest

from chronology import infer_comparisons


def source(ident, *lines):
    return {"id": ident, "kind": "revision", "source_format": "docx",
            "pages": [{"status": "native", "number": i, "blocks": [{"kind": "text", "text": content}]}
                      for i, content in enumerate(lines, 1)]}


class ChronologyTests(unittest.TestCase):
    def test_independent_families_and_three_editions(self):
        documents = [
            source("D01", "ПРИКАЗ", "01 февраля 2021 года № 12-Д", "Ред. от 01.03.2025"),
            source("D02", "Приказ № 17 от 07.07.2021", "Редакция от 01.03.2025"),
            source("D03", "Приказ от 01.02.2021 № 12-Д", "Первоначальная редакция"),
            source("D04", "Приказ от 01.02.2021 № 12-Д", "Ред. от 01.03.2024"),
        ]
        pairs, selection = infer_comparisons(documents)
        self.assertEqual([(p["before"], p["after"]) for p in pairs], [("D03", "D04"), ("D04", "D01")])
        self.assertTrue(selection["requires_review"])
        self.assertIn("D01, блок Word 3", selection["reasons"][("D04", "D01")])
        self.assertTrue(any("D02:" in note for note in selection["notes"]))

    def test_distinct_issuers_with_same_base_requisites_are_not_combined(self):
        pairs, selection = infer_comparisons([
            source("D01", "Министерство здравоохранения региона А",
                   "Приказ от 01.02.2021 № 12-Д", "Редакция от 01.03.2023"),
            source("D02", "Министерство здравоохранения региона Б",
                   "Приказ от 01.02.2021 № 12-Д", "Редакция от 01.03.2024"),
        ])
        self.assertEqual(pairs, [])
        self.assertTrue(any("издатели" in note for note in selection["notes"]))

    def test_recognizes_an_issuer_inside_a_single_line_header(self):
        later = source("D01", "Приказ Минздрава региона А от 01.02.2021 N 12-Д (ред. от 01.04.2024)")
        base = source("D02", "Министерство здравоохранения региона А", "Приказ № 12-Д от 01.02.2021",
                      "Первоначальная редакция")
        self.assertEqual(infer_comparisons([later, base])[0],
                         [{"before": "D02", "after": "D01", "mode": "revision"}])

    def test_explicit_amendment_is_linked_but_not_treated_as_full_edition(self):
        amendment = source("D01", "Приказ от 02.05.2024 № 123",
                           "О внесении изменений в приказ",
                           "1. Внести изменения в приказ Министерства от 01.02.2021 № 12-Д.")
        base = source("D02", "Приказ от 01.02.2021 № 12-Д", "Первоначальная редакция", "Учебный текст")
        pairs, selection = infer_comparisons([amendment, base])
        self.assertEqual(pairs, [{"before": "D02", "after": "D01", "mode": "amendment"}])
        self.assertEqual(amendment["kind"], "amendment")
        self.assertIn("D01, блок Word 3", selection["reasons"][("D02", "D01")])

    def test_distinct_base_orders_require_explicit_replacement_reference(self):
        later = source("D01", "Приказ от 02.05.2024 № 123", "Об утверждении учебного раздела",
                       "1. Признать утратившим силу приказ Министерства от 01.02.2021 № 12-Д.")
        base = source("D02", "Приказ от 01.02.2021 № 12-Д", "Об утверждении учебного раздела")
        self.assertEqual(infer_comparisons([later, base])[0],
                         [{"before": "D02", "after": "D01", "mode": "revision"}])
        later["pages"].pop()
        self.assertEqual(infer_comparisons([later, base])[0], [])


if __name__ == "__main__":
    unittest.main()
