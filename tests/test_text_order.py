import unittest

from membership_management.data.text_order import fold, name_sort_key


class FoldTest(unittest.TestCase):
    def test_drops_case_and_accents(self) -> None:
        self.assertEqual("alvaro ubeda nunez", fold("Álvaro Úbeda Núñez"))


class NameSortKeyTest(unittest.TestCase):
    def test_accented_names_sort_with_their_letter(self) -> None:
        names = [
            "Douglas Zeledón",
            "Freddy Ruiz",
            "Fátima Blandón",
            "Kevin Gutiérrez",
            "Kevin Gómez",
            "Álvaro Blandón",
        ]
        self.assertEqual(
            [
                "Álvaro Blandón",
                "Douglas Zeledón",
                "Fátima Blandón",
                "Freddy Ruiz",
                "Kevin Gómez",
                "Kevin Gutiérrez",
            ],
            sorted(names, key=name_sort_key),
        )

    def test_names_that_fold_alike_keep_a_stable_order(self) -> None:
        self.assertEqual(["Gomez", "Gómez"], sorted(["Gómez", "Gomez"], key=name_sort_key))


if __name__ == "__main__":
    unittest.main()
