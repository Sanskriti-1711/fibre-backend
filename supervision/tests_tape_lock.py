"""The app's lock rule, ported: three agreeing looks decide the number.

The TypeScript rule is pinned in
``FTTH_SURVEY_APP/fibre-mobile/tests/tape-lock.test.mts``. These tests pin the
same promises on the server side, because the number the stored-photo route
saves and the number the viewfinder locks must be decided identically.
"""

from django.test import SimpleTestCase

from supervision import tape_lock


def verdict(mm=None, *, usable=True, stage=None, reason=None, note=None):
    return {
        'usable': usable and mm is not None,
        'reading_mm': mm,
        'stage': stage,
        'reason': reason,
        'confidence': 'high',
        'low_confidence': False,
        'confidence_note': note,
    }


class NextLockTests(SimpleTestCase):
    def feed(self, frames):
        streak, locks = [], []
        for mm in frames:
            streak, lock = tape_lock.next_lock(streak, mm)
            locks.append(lock)
        return streak, locks

    def test_the_contract_is_three_frames_within_15_mm(self):
        self.assertEqual(tape_lock.LOCK_FRAMES, 3)
        self.assertEqual(tape_lock.LOCK_TOLERANCE_MM, 15.0)

    def test_three_agreeing_frames_lock_on_the_third(self):
        _streak, locks = self.feed([1000, 1008, 1010])
        self.assertEqual(locks[:2], [None, None])
        self.assertEqual(locks[2], {'mm': 1010.0, 'frames': 3})

    def test_two_frames_are_not_a_lock(self):
        streak, locks = self.feed([1000, 1008])
        self.assertEqual(locks, [None, None])
        self.assertEqual(streak, [1000.0, 1008.0])

    def test_a_refusal_breaks_the_run(self):
        _streak, locks = self.feed([1000, 1008, None, 1005])
        self.assertEqual(locks, [None, None, None, None])

    def test_a_jump_cannot_lock_on_the_frames_before_it(self):
        _streak, locks = self.feed([1000, 1000, 1200, 1200, 1200])
        self.assertEqual(locks[:4], [None, None, None, None])
        self.assertEqual(locks[4], {'mm': 1200.0, 'frames': 3})

    def test_a_spread_of_exactly_15_mm_still_locks(self):
        _streak, locks = self.feed([1000, 1007, 1015])
        self.assertEqual(locks[2], {'mm': 1015.0, 'frames': 3})

    def test_a_spread_of_16_mm_does_not_lock(self):
        _streak, locks = self.feed([1000, 1008, 1016])
        self.assertIsNone(locks[2])

    def test_the_streak_keeps_only_the_last_three(self):
        streak, _locks = self.feed([1000, 1000, 1200, 1200])
        self.assertEqual(streak, [1000.0, 1200.0, 1200.0])


class ReadLockedTests(SimpleTestCase):
    def read(self, answers, **kwargs):
        looks = []

        def read_once(look):
            looks.append(look)
            return answers[min(look, len(answers) - 1)]

        reading, lock = tape_lock.read_locked(read_once, **kwargs)
        return reading, lock, looks

    def test_three_agreeing_looks_answer_the_locked_number(self):
        reading, lock, looks = self.read([verdict(1000), verdict(1008), verdict(1010)])
        self.assertEqual(looks, [0, 1, 2])
        self.assertEqual(reading['reading_mm'], 1010)
        self.assertEqual(lock['reads'], [1000.0, 1008.0, 1010.0])

    def test_a_refused_look_restarts_the_run(self):
        answers = [
            verdict(1000),
            verdict(usable=False, stage='provider'),
            verdict(1002),
            verdict(1004),
            verdict(1006),
        ]
        reading, lock, looks = self.read(answers)
        # The first look cannot count towards the lock: the refusal cleared it.
        self.assertEqual(len(looks), 5)
        self.assertIsNotNone(lock)
        self.assertEqual(reading['reading_mm'], 1006)
        # `reads` is every usable look, including the one the refusal cut off,
        # so a reviewer can see the history the lock was decided on.
        self.assertEqual(lock['reads'], [1000.0, 1002.0, 1004.0, 1006.0])

    def test_looks_that_never_agree_are_marked_low_confidence(self):
        reading, lock, _looks = self.read(
            [verdict(400), verdict(1000), verdict(2000), verdict(400), verdict(1000)]
        )
        self.assertIsNone(lock)
        self.assertTrue(reading['low_confidence'])
        self.assertEqual(reading['confidence'], 'low')
        # The most-supported value is still given, and the note says the looks
        # disagreed rather than pretending they did.
        self.assertEqual(reading['reading_mm'], 1000)
        self.assertIn('did not agree within 15 mm', reading['confidence_note'])

    def test_no_usable_look_answers_with_the_refusal(self):
        reading, lock, _looks = self.read(
            [verdict(usable=False, stage='vision', reason='no tape')]
        )
        self.assertIsNone(lock)
        self.assertFalse(reading['usable'])
        self.assertEqual(reading['stage'], 'vision')

    def test_the_time_budget_stops_new_looks(self):
        # The app aborts at 120 s, so a slow host must answer with what it has.
        reading, lock, looks = self.read([verdict(1000), verdict(2000)], budget_s=0)
        self.assertEqual(len(looks), 1)
        self.assertIsNone(lock)
        self.assertTrue(reading['low_confidence'])

    def test_looks_never_exceed_the_budget(self):
        _reading, _lock, looks = self.read(
            [verdict(400), verdict(1000), verdict(2000), verdict(400), verdict(1000)]
        )
        self.assertLessEqual(len(looks), tape_lock.MAX_READS)
