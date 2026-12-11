import logging
import uuid

from atlas_db.models.evaluation import (
    CapabilityProfile,
    EvaluationResult,
    EvaluationStrategy,
    EvaluationStrategyVersion,
    StrategyType,
)
from atlas_db.models.execution import ExecutionStatus
from atlas_db.repositories.evaluation import (
    CapabilityProfileRepository,
    CapabilityScoreRepository,
    EvaluationResultRepository,
    EvaluationStrategyRepository,
    EvaluationStrategyVersionRepository,
)
from atlas_db.repositories.execution import ExecutionRepository, ModelOutputRepository
from atlas_db.repositories.tasks import TestCaseRepository
from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from apps.backend.evaluation import ExactMatchStrategy

logger = logging.getLogger(__name__)

# Agent-facing per-case evaluation methods mapped onto the canonical
# StrategyType taxonomy stored on EvaluationStrategy rows.
EVALUATION_METHOD_TO_STRATEGY_TYPE: dict[str, StrategyType] = {
    "exact_match": StrategyType.EXACT_MATCH,
    "numeric": StrategyType.EXACT_MATCH,
    "accepted_answers": StrategyType.EXACT_MATCH,
    "llm_judge": StrategyType.LLM_JUDGE,
    "rubric": StrategyType.LLM_JUDGE,
}

# Canonical singleton strategy names per type. EXACT_MATCH must keep the
# historical name so new code converges on rows created by older evaluations.
_STRATEGY_TYPE_NAMES: dict[StrategyType, str] = {
    StrategyType.EXACT_MATCH: "System Exact Match",
    StrategyType.LLM_JUDGE: "System LLM Judge",
    StrategyType.SCRIPT: "System Script",
}

_STRATEGY_VERSION_STRING = "v1.0"


def get_or_create_system_strategy_version(
    db: Session, strategy_type: StrategyType
) -> EvaluationStrategyVersion:
    """Return the canonical v1.0 system strategy version for a strategy type.

    Race-safe: creation happens inside a SAVEPOINT so a concurrent creator
    winning the unique constraint never rolls back the caller's transaction.
    """
    strategy_repo = EvaluationStrategyRepository(db)
    version_repo = EvaluationStrategyVersionRepository(db)

    strategy = strategy_repo.get_by(type=strategy_type)
    if not strategy:
        try:
            with db.begin_nested():
                strategy = strategy_repo.create(
                    EvaluationStrategy(
                        name=_STRATEGY_TYPE_NAMES[strategy_type], type=strategy_type
                    ),
                    commit=False,
                )
        except IntegrityError:
            strategy = strategy_repo.get_by(type=strategy_type)
            if not strategy:
                raise

    version = version_repo.get_by(strategy_id=strategy.id, version_string=_STRATEGY_VERSION_STRING)
    if not version:
        try:
            with db.begin_nested():
                version = version_repo.create(
                    EvaluationStrategyVersion(
                        strategy_id=strategy.id, version_string=_STRATEGY_VERSION_STRING
                    ),
                    commit=False,
                )
        except IntegrityError:
            version = version_repo.get_by(
                strategy_id=strategy.id, version_string=_STRATEGY_VERSION_STRING
            )
            if not version:
                raise

    return version


def resolve_strategy_version_for_method(
    db: Session, evaluation_method: str | None
) -> EvaluationStrategyVersion:
    """Map an agent-facing evaluation_method to its system strategy version.

    Raises ValueError for unsupported methods so callers never persist
    benchmark versions that cannot be evaluated.
    """
    method = (evaluation_method or "").strip().lower() or "exact_match"
    strategy_type = EVALUATION_METHOD_TO_STRATEGY_TYPE.get(method)
    if strategy_type is None:
        supported = ", ".join(sorted(EVALUATION_METHOD_TO_STRATEGY_TYPE))
        raise ValueError(
            f"Unsupported evaluation_method '{evaluation_method}'. Supported methods: {supported}"
        )
    return get_or_create_system_strategy_version(db, strategy_type)


class EvaluationService:
    def __init__(self, db: Session):
        self.db = db
        self.execution_repo = ExecutionRepository(db)
        self.model_output_repo = ModelOutputRepository(db)
        self.test_case_repo = TestCaseRepository(db)
        self.strategy_repo = EvaluationStrategyRepository(db)
        self.strategy_version_repo = EvaluationStrategyVersionRepository(db)
        self.eval_result_repo = EvaluationResultRepository(db)
        self.cap_profile_repo = CapabilityProfileRepository(db)
        self.cap_score_repo = CapabilityScoreRepository(db)

        self.exact_match = ExactMatchStrategy()

    def _get_or_create_strategy_version(self) -> EvaluationStrategyVersion:
        return get_or_create_system_strategy_version(self.db, StrategyType.EXACT_MATCH)

    def evaluate_execution(self, execution_id: uuid.UUID, force: bool = False) -> CapabilityProfile:
        """
        Evaluates a completed execution synchronously inside a single transaction.
        load -> validate -> compute -> persist -> aggregate -> commit
        """
        # 1. Load & Validate
        execution = self.execution_repo.get(execution_id)
        if not execution:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Execution not found")

        if execution.status != ExecutionStatus.COMPLETED:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Execution must be COMPLETED to evaluate. Current status: {execution.status.value}",
            )

        # Check idempotency
        existing_profile = self.cap_profile_repo.get_by(execution_id=execution_id)
        if existing_profile:
            if not force:
                return existing_profile

            # If force=True, we delete the old profile and results, which should cascade
            self.cap_profile_repo.delete(existing_profile.id)
            self.db.flush()

            # Delete old evaluation results
            model_outputs = self.model_output_repo.list(execution_id=execution_id)
            output_ids = [mo.id for mo in model_outputs]
            if output_ids:
                old_results = (
                    self.db.query(EvaluationResult)
                    .filter(EvaluationResult.model_output_id.in_(output_ids))
                    .all()
                )
                for res in old_results:
                    self.db.delete(res)
                self.db.flush()

        # 2. Compute
        model_outputs = self.model_output_repo.list(execution_id=execution_id)
        strategy_version = self._get_or_create_strategy_version()

        evaluation_results = []
        total_score = 0.0

        for output in model_outputs:
            test_case = self.test_case_repo.get(output.test_case_id)
            if not test_case:
                continue

            raw_out = str(output.raw_output).strip()
            raw_lower = raw_out.lower()

            # Parse expected_output
            expected_data = test_case.expected_output
            if isinstance(expected_data, dict):
                exp = str(expected_data.get("expected_answer", "")).strip()
                method = expected_data.get("evaluation_method", "exact_match")
                accepted_answers = expected_data.get("accepted_answers", [exp])
                rubric_criteria = expected_data.get("rubric_criteria", [])
            else:
                exp = str(expected_data).strip()
                method = "exact_match"
                accepted_answers = [exp]
                rubric_criteria = []

            passed = False
            score = 0.0
            reasoning = ""

            if raw_out.startswith("ERROR:"):
                passed = False
                score = 0.0
                reasoning = f"Execution/provider error (not a model answer): {raw_out[:500]}"
            elif method == "numeric":
                import re

                nums_raw = re.findall(r"[-+]?\d*\.\d+|\d+", raw_out)
                nums_exp = re.findall(r"[-+]?\d*\.\d+|\d+", exp)
                if nums_raw and nums_exp and nums_raw[0] == nums_exp[0]:
                    passed = True
                    score = 1.0
                    reasoning = f"Numeric value equality verified ({nums_raw[0]} == {nums_exp[0]})"
                else:
                    passed = exp.lower() in raw_lower
                    score = 1.0 if passed else 0.0
                    reasoning = (
                        "Numeric match passed"
                        if passed
                        else f"Expected numeric value '{exp}', got '{raw_out}'"
                    )

            elif method == "accepted_answers":
                passed = any(ans.lower() in raw_lower for ans in accepted_answers)
                score = 1.0 if passed else 0.0
                reasoning = (
                    f"Matched accepted answer variant in {accepted_answers}"
                    if passed
                    else f"Output did not match any accepted variants: {accepted_answers}"
                )

            elif method in ("llm_judge", "rubric"):
                try:
                    from packages.llm.clients.gemini import GeminiClient
                    from packages.llm.models.prompt import Prompt
                    import json

                    client = GeminiClient()
                    eff_rubric = (
                        rubric_criteria
                        if rubric_criteria
                        else [f"Matches the expected answer semantically: {exp}"]
                    )

                    system_instruction = (
                        "You are an impartial expert evaluator. Your job is to evaluate if a model's output satisfies the given rubric criteria based on the expected answer.\n"
                        "Provide your evaluation in JSON format with two keys:\n"
                        "- 'passed': a boolean (true if the output broadly satisfies the criteria, false otherwise)\n"
                        "- 'reasoning': a short string explaining your decision.\n"
                        "Output ONLY valid JSON."
                    )
                    user_prompt = (
                        f"Expected Answer / Intent: {exp}\n"
                        f"Rubric Criteria: {eff_rubric}\n"
                        f"Model Output: {raw_out}\n\n"
                        "Evaluation JSON:"
                    )

                    response = client.generate(
                        "gemini-3.1-flash-lite",
                        Prompt(user=user_prompt, system=system_instruction),
                        temperature=0.0,
                    )
                    text = response.response.strip()
                    if text.startswith("```json"):
                        text = text[7:]
                    if text.startswith("```"):
                        text = text[3:]
                    if text.endswith("```"):
                        text = text[:-3]
                    text = text.strip()

                    parsed = json.loads(text)
                    passed = bool(parsed.get("passed", False))
                    score = 1.0 if passed else 0.0
                    reasoning = parsed.get("reasoning", "LLM Judge provided no reasoning.")
                except Exception as e:
                    passed = False
                    score = 0.0
                    reasoning = f"LLM Judge evaluation failed: {e}"

            else:  # exact_match
                passed, score, metrics = self.exact_match.evaluate(
                    reference=exp, prediction=raw_out
                )
                reasoning = (
                    "Exact match verification passed"
                    if passed
                    else f"Expected '{exp}', got '{raw_out}'"
                )

            result = EvaluationResult(
                model_output_id=output.id,
                strategy_version_id=strategy_version.id,
                passed=passed,
                confidence=1.0,
                raw_measurements={
                    "evaluation_method": method,
                    "expected_answer": exp,
                    "accepted_answers": accepted_answers,
                    "rubric_criteria": rubric_criteria,
                    "score": score,
                },
                reasoning=reasoning,
            )
            evaluation_results.append(result)
            total_score += score

        # 3. Persist individual results
        for res in evaluation_results:
            self.eval_result_repo.create(res)

        # 4. Aggregate & Persist profile
        overall_score = (total_score / len(evaluation_results)) if evaluation_results else 0.0

        profile = self.cap_profile_repo.create(
            CapabilityProfile(
                execution_id=execution_id,
                evaluation_id=evaluation_results[0].id if evaluation_results else uuid.uuid4(),
                strategy_version_id=strategy_version.id,
                overall_score=overall_score,
                profile_metadata={
                    "total_outputs": len(model_outputs),
                    "evaluated_outputs": len(evaluation_results),
                    "strategy": "exact_match",
                    "version": "v1.0",
                },
            )
        )

        # 5. Commit happens implicitly by FastAPI dependency (if router calls db.commit)
        # or we explicitly flush here to ensure we have the objects.
        self.db.flush()
        return profile
