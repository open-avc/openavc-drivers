"""Validation for equipment and model coverage in the public catalog."""
import re

from pydantic import BaseModel, ConfigDict, field_validator

from _vendor.spec import CONFIDENCE_LEVELS


# Public catalog copy, including the Programmer and manufacturer pages.
# Catch work-log language without rejecting concrete test scope or a product
# feature such as an overnight schedule. Editorial review still matters.
_WORK_NOTE = re.compile(
    r"\b(?:todo|fixme|tbd|wip|internal (?:only|note|use)|private note|"
    r"(?:bench|test|audit) (?:log|checklist|session|run|unit)|on (?:the|our|my) bench|"
    r"(?:i|we) (?:tried|tested|still|need|saw|ran|didn['’]t|haven['’]t|will|should)|"
    r"(?:not|never) (?:yet |been )?(?:tried|exercised|run (?:on|against|over))|"
    r"(?:still (?:need|needs|to)|left to|to be|need to) (?:be )?(?:tested|test|try|check|verify)|"
    r"(?:try|check|test|verify|retest) (?:again |this )?(?:later|tomorrow|next week)|"
    r"(?:overnight|bench) (?:sleep|wake|test|check)[^.]{0,48}(?:pending|not|untried)|"
    r"(?:hardware|physical|field|model) (?:verification|qualification|testing) (?:is )?pending|"
    r"awaiting (?:hardware|physical|field|model) (?:verification|qualification|testing)|"
    r"(?:audit|ticket|issue|backlog|task) #\d+)\b"
    r"|(?:[A-Z]:\\Users\\|/(?:Users|home)/[^/]+/|openavc-device-audit-\S+\.zip)",
    re.IGNORECASE,
)


class CompatibleModelsEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manufacturer: str
    models: list[str]
    confidence: str
    notes: str | None = None

    @field_validator("notes")
    @classmethod
    def _public_notes(cls, value: str | None) -> str | None:
        if value and _WORK_NOTE.search(" ".join(value.split())):
            raise ValueError(
                "Model notes are public. Describe the equipment, verified functions, "
                "requirements and limits. Keep test logs and follow-up tasks in private records."
            )
        return value

    @field_validator("confidence")
    @classmethod
    def _confidence(cls, v: str) -> str:
        if v not in CONFIDENCE_LEVELS:
            raise ValueError(f"must be one of {CONFIDENCE_LEVELS}")
        return v

    @field_validator("models")
    @classmethod
    def _models(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("models list cannot be empty")
        for m in v:
            if not isinstance(m, str) or not m.strip():
                raise ValueError(f"each model must be a non-empty string, got {m!r}")
        return v
