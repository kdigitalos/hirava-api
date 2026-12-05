from datetime import date
from decimal import Decimal
import json
from typing import Annotated, Literal
from pydantic import EmailStr, Field, JsonValue, model_validator
from app.core.schemas import Input


Money = Annotated[Decimal, Field(ge=0, max_digits=16, decimal_places=2)]
QUESTION_TYPES = ("short_text", "long_text", "yes_no", "single_choice", "multiple_choice", "number", "date")
CHOICE_TYPES = ("single_choice", "multiple_choice")


class ApplicationQuestion(Input):
    """A question candidates answer when applying through the public job link."""
    id: str = Field(pattern=r"^[a-z0-9]{6,32}$")
    label: str = Field(min_length=1, max_length=300)
    type: Literal[QUESTION_TYPES]
    required: bool = False
    help_text: str = Field(default="", max_length=300)
    options: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=50)

    @model_validator(mode="after")
    def validate_options(self):
        if self.type in CHOICE_TYPES:
            if len(self.options) < 2:
                raise ValueError(f"Give at least two choices for “{self.label}”")
            if len({option.casefold() for option in self.options}) != len(self.options):
                raise ValueError(f"Choices must be different for “{self.label}”")
        elif self.options:
            raise ValueError(f"Only choice questions can have choices (“{self.label}”)")
        return self


def unique_question_ids(questions):
    if len({question.id for question in questions}) != len(questions):
        raise ValueError("Each application question needs a different id")
    return questions


ApplicationQuestions = Annotated[list[ApplicationQuestion], Field(default_factory=list, max_length=25)]

# The optional "Your experience" fields on every apply form (see public_intake.STANDARD_FIELDS). Per job they can be
# hidden or made required; a job without settings shows all except gender and date of birth, none required.
STANDARD_FIELD_KEYS = ("total_experience", "notice_period", "current_job_title", "current_company", "current_ctc", "expected_ctc",
                       "current_location", "location_preference", "skills", "linkedin", "referred_by", "available_time",
                       "gender", "date_of_birth")


class StandardFieldSetting(Input):
    show: bool = True
    required: bool = False

    @model_validator(mode="after")
    def validate_setting(self):
        if self.required and not self.show:
            raise ValueError("A hidden field cannot be required")
        return self


StandardFieldSettings = dict[Literal[STANDARD_FIELD_KEYS], StandardFieldSetting]

# Interview rounds a recruiter sets per job. Existing interview storage holds four levels (L1 + S2..S4),
# so a job can have one to four rounds; each round has a type and an optional display name.
ROUND_TYPES = ("ai_video", "ai_audio", "face_to_face", "tr1", "tr2", "video", "voice", "whatsapp", "telephonic")
AI_ROUND_TYPES = ("ai_video", "ai_audio")
MAX_INTERVIEW_ROUNDS = 4


class InterviewRound(Input):
    type: Literal[ROUND_TYPES]
    name: str = Field(default="", max_length=80)


InterviewRounds = Annotated[list[InterviewRound], Field(default_factory=list, max_length=MAX_INTERVIEW_ROUNDS)]


class JobDetails(Input):
    company_name: str = Field(default="", max_length=255)
    department: str = Field(default="", max_length=255)
    location: str = Field(default="", max_length=2000)
    job_type: str = Field(default="", max_length=100)
    work_mode: str = Field(default="", max_length=100)
    experience_years: int | None = Field(default=None, ge=0, le=50)
    notice_period: str = Field(default="", max_length=100)
    recruiter_id: str | None = Field(default=None, min_length=1, max_length=36)
    hiring_due_date: date | None = None
    date_opened: date | None = None
    target_date: date | None = None
    job_link: str = Field(default="", max_length=2000)
    budget: Money | None = None
    salary_min: Money | None = None
    salary_max: Money | None = None
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")
    no_of_openings: int = Field(default=1, ge=1, le=100000)
    required_skills: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(default_factory=list, max_length=200)
    hiring_flow: str = Field(default="", max_length=20000)
    application_questions: ApplicationQuestions
    standard_fields: StandardFieldSettings = Field(default_factory=dict)
    interview_rounds: InterviewRounds
    extra_fields: JsonValue = Field(default_factory=dict)
    logo: Literal["google", "facebook", "default"] = "default"

    @model_validator(mode="after")
    def validate_details(self):
        if self.salary_min is not None and self.salary_max is not None and self.salary_max < self.salary_min:
            raise ValueError("Maximum salary cannot be less than minimum salary")
        if any(value is not None for value in (self.budget, self.salary_min, self.salary_max)) and not self.currency:
            raise ValueError("Currency is required for monetary amounts")
        if len(json.dumps(self.extra_fields, ensure_ascii=False, allow_nan=False).encode('utf-8')) > 65536:
            raise ValueError("Custom job fields exceed 64 KiB")
        if self.job_link and not self.job_link.startswith(('https://', 'http://')):
            raise ValueError("Job link must use HTTP or HTTPS")
        unique_question_ids(self.application_questions)
        return self


class RequisitionCreate(Input):
    position_id: str | None = Field(default=None, min_length=1, max_length=36)
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(min_length=1, max_length=20000)
    job_details: JobDetails = Field(default_factory=JobDetails)


class RequisitionUpdate(Input):
    expected_version: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, min_length=1, max_length=20000)
    job_details: JobDetails | None = None

    @model_validator(mode="after")
    def validate_change(self):
        changes = self.model_fields_set - {'expected_version'}
        if not changes or any(getattr(self, name) is None for name in changes):
            raise ValueError("Provide at least one non-null field to update")
        return self


class CandidateCreate(Input):
    name: str = Field(min_length=1, max_length=200)
    email: EmailStr
    consent: Literal[True]
    consent_notice: str = Field(min_length=1, max_length=100)


class ApplicationCreate(Input):
    candidate_id: str
    requisition_id: str


class ApplicationTransition(Input):
    status: Literal["screening", "interviewing", "selected", "rejected", "withdrawn"]
    reason: str = Field(min_length=3, max_length=2000)


class InterviewRoundsUpdate(Input):
    expected_version: int = Field(ge=1)
    rounds: InterviewRounds = Field(min_length=1, max_length=MAX_INTERVIEW_ROUNDS)


class ApplicationQuestionsUpdate(Input):
    expected_version: int = Field(ge=1)
    questions: ApplicationQuestions
    # Omitted: the job's standard-field settings stay as they are.
    standard_fields: StandardFieldSettings | None = None

    @model_validator(mode="after")
    def validate_ids(self):
        unique_question_ids(self.questions)
        return self
