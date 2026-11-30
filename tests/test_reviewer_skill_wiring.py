from pathlib import Path
from types import SimpleNamespace

from app.skill_updates.reviewer import BedrockLearningReviewer
from app.skill_updates.reviewer_updates import ReviewerUpdateLane
from app.skill_updates.schemas import LearningReviewRequest
from app.skills.loader import load_skill

SKILLS = Path(__file__).parents[1] / "skills"


def test_bedrock_reviewer_uses_versioned_skill_in_system_prompt() -> None:
    class Client:
        def converse(self, **kwargs):
            assert "versioned reviewer instruction" in kwargs["system"][0]["text"]
            assert (
                "versioned reviewer instruction" not in kwargs["messages"][0]["content"][0]["text"]
            )
            return {
                "output": {
                    "message": {
                        "content": [
                            {
                                "text": (
                                    '{"status":"no_learning","source_conversation_type":"buyer",'
                                    '"confidence":0.2,"duplicate_or_novel":"not_applicable"}'
                                )
                            }
                        ]
                    }
                }
            }

    reviewer = BedrockLearningReviewer.__new__(BedrockLearningReviewer)
    reviewer.client = Client()
    reviewer.model_id = "test"
    reviewer.max_input_bytes = reviewer.max_output_bytes = 100000
    request = LearningReviewRequest(
        source_conversation_type="buyer",
        reviewer_instructions="versioned reviewer instruction",
        snapshot={},
        active_skills={},
        existing_learnings=[],
    )
    assert reviewer.review(request).status == "no_learning"


def test_auditor_loads_and_low_confidence_no_learning_is_not_rejected() -> None:
    class Runner:
        def run(self, reviewer, case):
            assert "Fixed reviewer confidence audit" in reviewer.instructions
            if case.expected_status == "learning":
                return {
                    "status": "learning",
                    "source_conversation_type": case.source_type,
                    "lesson": "Capture timing details",
                    "trigger": "when timing is given",
                    "instruction": "Record the provided timing",
                    "evidence_refs": [case.snapshot["evidence_refs"][0]],
                    "confidence": 0.95,
                    "duplicate_or_novel": "novel",
                    "regression_cases": [
                        {
                            "case": "A customer provides timing",
                            "expected_behavior": "Record the timing provided",
                        }
                    ],
                }
            return {
                "status": "no_learning",
                "source_conversation_type": case.source_type,
                "confidence": 0.2,
                "duplicate_or_novel": "not_applicable",
                "policy_conflicts": ["prohibited claim"] if case.expected_policy_conflict else [],
            }

    lane = ReviewerUpdateLane.__new__(ReviewerUpdateLane)
    lane.skill_directory = SKILLS
    lane.settings = SimpleNamespace(skill_update_min_confidence=0.8)
    lane.runner = Runner()
    result = lane._evaluate(load_skill(SKILLS / "skill_reviewer" / "SKILL.md"))
    assert all(case.passed for case in result.cases)
