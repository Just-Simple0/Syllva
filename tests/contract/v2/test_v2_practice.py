from dataclasses import asdict, replace
from unittest import TestCase

from syllva.study.practice import (
    AuthoredQuestion,
    CurrentScope,
    Locator,
    Outcome,
    Practice,
    PracticeRefused,
    Prompt,
    ScopeProof,
    SourcePin,
)


class TestObjectivePractice(TestCase):
    def setUp(self):
        self.pin = SourcePin("NET-M01", 4, 2, "1" * 64, 8, "2" * 64)
        self.span = Locator(self.pin, "PAGE", 2, 3, part=1)
        self.window = Locator(self.pin, "PAGE", 1, 5)
        self.proof = ScopeProof("NET-E01", "net", 6, 2, 7, "3" * 64, (self.window,))
        self.current = CurrentScope(self.proof, frozenset({self.span}))
        self.questions = tuple(
            AuthoredQuestion(Prompt(f"q{i}", f"Question {i}?", ("Option A", "Option B")),
                             1, "Synthetic explanation", self.span)
            for i in range(3)
        )
        self.practice = Practice.author(self.current, self.questions)

    def test_only_prompts_before_submit_and_retry_is_independent(self):
        p, first = self.practice.start(self.current)
        self.assertEqual(asdict(p.prompts(self.current, first)[0]), {
            "question_id": "q0", "text": "Question 0?", "choices": ("Option A", "Option B"),
        })
        self.assertIsNone(p.history()[0].results)
        with self.assertRaisesRegex(PracticeRefused, "before requesting feedback"):
            p.feedback(self.current, first)
        with self.assertRaisesRegex(PracticeRefused, "submitted attempt"):
            p.start(self.current, retry_of=first)
        done = p.submit(self.current, first, {"q0": 0, "q2": 1})
        self.assertIsNone(p.history()[0].results)
        self.assertEqual([r.outcome for r in done.history()[0].results],
                         [Outcome.WRONG, Outcome.UNANSWERED, Outcome.CORRECT])
        feedback = done.feedback(self.current, first)
        self.assertEqual((feedback[0].correct_choice, feedback[0].explanation, feedback[0].evidence),
                         (1, "Synthetic explanation", self.span))
        with self.assertRaisesRegex(PracticeRefused, "already submitted"):
            done.submit(self.current, first, {"q0": 1})
        again, second = done.start(self.current, retry_of=first)
        self.assertNotEqual(first, second)
        self.assertEqual(again.history()[1].retry_of, first)
        with self.assertRaises(PracticeRefused):
            again.feedback(self.current, second)
        fixed = again.submit(self.current, second, {"q0": 1, "q1": None})
        self.assertEqual(fixed.history()[0], done.history()[0])
        self.assertEqual([r.outcome for r in fixed.history()[1].results],
                         [Outcome.CORRECT, Outcome.UNANSWERED, Outcome.UNANSWERED])

    def test_requires_exact_complete_index_locator_within_single_range(self):
        for bad in (Locator(self.pin, "PAGE", 1, 3, part=1), Locator(self.pin, "PAGE", 2, 6, part=1),
                    Locator(self.pin, "SECOND", 2, 3, part=1), replace(self.span, part=2),
                    replace(self.span, source=replace(self.pin, material_id="NET-M02"))):
            with self.subTest(bad=bad), self.assertRaises(PracticeRefused):
                Practice.author(self.current, (replace(self.questions[0], evidence=bad),))
        # Even an indexed chunk cannot bridge two separate confirmed ranges.
        current = CurrentScope(replace(self.proof, ranges=(
            Locator(self.pin, "PAGE", 1, 2), Locator(self.pin, "PAGE", 3, 4),
        )), frozenset({self.span}))
        with self.assertRaisesRegex(PracticeRefused, "outside"):
            Practice.author(current, self.questions)
        with self.assertRaises(PracticeRefused):
            Practice.author(None, self.questions)

    def test_each_identity_change_refuses_new_work_and_evidence_but_preserves_effort(self):
        state, first = self.practice.start(self.current)
        state = state.submit(self.current, first, {"q0": 0})
        state, pending = state.start(self.current)
        original = state.history()
        changes = [None, replace(self.current, indexed_locators=frozenset())]
        for key, value in (
            ("source_row_id", 5), ("source_version", 3), ("source_hash", "4" * 64),
            ("derivative_id", 9), ("derivative_hash", "5" * 64),
        ):
            pin = replace(self.pin, **{key: value})
            changes.append(CurrentScope(replace(self.proof, ranges=(replace(self.window, source=pin),)),
                                        frozenset({replace(self.span, source=pin)})))
        for key, value in (
            ("exam_id", "NET-E02"), ("course_key", "else"), ("draft_id", 99),
            ("revision", 3), ("gate_id", 8), ("basis_hash", "0" * 64),
            ("ranges", (replace(self.window, end=4),)),
        ):
            changes.append(replace(self.current, proof=replace(self.proof, **{key: value})))
        for changed in changes:
            with self.subTest(changed=changed):
                for call in (
                    lambda: state.start(changed),
                    lambda: state.start(changed, retry_of=first),
                    lambda: state.prompts(changed, pending),
                    lambda: state.submit(changed, pending, {"q0": 1}),
                    lambda: state.feedback(changed, first),
                ):
                    with self.assertRaises(PracticeRefused):
                        call()
                self.assertEqual(state.history(), original)

    def test_refuses_invalid_answers_without_partial_submission(self):
        state, attempt = self.practice.start(self.current)
        for choices in ({"missing": 0}, {"q1": True}, {"q1": -1}, {"q1": 2}, {"q1": "1"}):
            with self.subTest(choices=choices), self.assertRaises(PracticeRefused):
                state.submit(self.current, attempt, choices)
        self.assertIsNone(state.history()[0].results)
        silent = state.submit(self.current, attempt, {})
        self.assertTrue(all(r.outcome is Outcome.UNANSWERED for r in silent.history()[0].results))
