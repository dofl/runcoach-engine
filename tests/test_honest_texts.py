"""Explanation texts must not claim more than the app knows (synthetic data)."""

import unittest
from dataclasses import fields

from engine.optimizer import ScoreBreakdown, _load_note
from web.components import format_race_estimate, format_race_pace_estimate, load_word


def _score(cv: float, mech: float) -> ScoreBreakdown:
    values = {f.name: 0 for f in fields(ScoreBreakdown)}
    return ScoreBreakdown(**{**values, "peak_cv_acwr": cv, "peak_mech_acwr": mech})


class LoadNoteTest(unittest.TestCase):
    def test_each_peak_is_compared_with_its_own_limit(self) -> None:
        # 1.28 is above the lower (legs) limit, but it is the heart peak and that limit is 1.33
        note = _load_note(_score(1.28, 1.10), 1.33, 1.30, False)
        self.assertNotIn("Let op", note)

    def test_a_peak_above_its_limit_is_said_plainly(self) -> None:
        note = _load_note(_score(1.10, 1.44), 1.33, 1.30, False)
        self.assertIn("boven de grens die de app zelf aanhoudt", note)
        self.assertIn("voor je benen 1,44", note)
        self.assertIn("grens van de app: 1,30", note)
        self.assertNotIn("hart en longen", note)
        self.assertNotIn("veilig", note)

    def test_both_peaks_and_a_hair_above(self) -> None:
        note = _load_note(_score(1.50, 1.3001), 1.33, 1.30, True)
        self.assertIn("voor hart en longen 1,50", note)
        self.assertIn("voor je benen net boven 1,30", note)
        self.assertIn("wedstrijdweek telt hierbij niet mee", note)


class EstimateTest(unittest.TestCase):
    def test_predictions_have_no_false_precision(self) -> None:
        self.assertEqual(format_race_estimate(2977), "±50 min")
        self.assertEqual(format_race_estimate(6601), "±1:50 u")
        self.assertEqual(format_race_estimate(0), "—")
        self.assertEqual(format_race_pace_estimate(2977, 10.0), "±5:00/km")

    def test_load_in_words(self) -> None:
        self.assertEqual(
            [load_word(x) for x in (0.5, 1.0, 1.44)], ["minder dan gewend", "ongeveer gewend", "meer dan gewend"]
        )


if __name__ == "__main__":
    unittest.main()
