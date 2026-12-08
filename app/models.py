"""Structured output types shared by the agents, API and evals.

No defaults on agent output fields: the Agents SDK sends a strict JSON schema, where every field
is required (nullable fields use `X | None`).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

Table = Literal["conditions", "observations", "medications", "immunizations", "procedures"]
Grouping = Literal["none", "payer", "gender", "race", "ethnicity", "age_band", "county"]
Timing = Literal[
    "active_in_period",       # condition/medication: start <= period_end AND (stop IS NULL OR stop >= period_start)
    "during_period",          # any event dated within [period_start, period_end)
    "most_recent_in_period",  # observation: the patient's latest value in the period meets value_filter
    "ever_before_end",        # any event dated before period_end
]


class CodeSet(BaseModel):
    concept: str = Field(description="Short concept name, e.g. 'type 2 diabetes'. Criteria refer to it.")
    table: Table
    system: str = Field(description="SNOMED-CT, LOINC, RxNorm or CVX")
    codes: list[str] = Field(description="Exact codes returned by lookup_codes. Never invented.")
    descriptions: list[str] = Field(description="Description of each code, same order as codes.")


class ValueFilter(BaseModel):
    op: Literal[">", ">=", "<", "<=", "="]
    value: float
    units: str | None


class Criterion(BaseModel):
    description: str = Field(description="Plain-English statement of this criterion.")
    concept: str = Field(description="Name of a CodeSet in codes_used.")
    timing: Timing
    value_filter: ValueFilter | None = Field(description="Only for observations with a threshold, else null.")


class MetricSpec(BaseModel):
    status: Literal["ready", "needs_clarification", "refused"]
    message: str = Field(description="ready: one-sentence summary. needs_clarification: the question to ask. "
                                     "refused: why, and what aggregate alternative is possible.")
    name: str = Field(description="Short metric name, e.g. 'Diabetics with an A1c test (12 mo), by payer'.")
    population: str = Field(description="Plain-English eligible population (denominator), incl. age/alive rules.")
    age_min: int | None
    age_max: int | None
    alive_at_period_end: bool
    require_encounter_in_period: bool = Field(
        description="Population measures (screenings, vaccines in an age group): true = only 'active' patients "
                    "with at least one encounter in the period. Usually false for condition-based measures.")
    denominator: list[Criterion] = Field(description="ALL must hold (AND). May be empty for population measures "
                                                     "defined only by age / alive / encounter.")
    numerator: list[Criterion] = Field(description="Among denominator patients; combined per numerator_match.")
    numerator_match: Literal["all", "any"] = Field(
        description="'all' = every numerator criterion must hold (AND); 'any' = at least one (OR), "
                    "e.g. uncontrolled BP = systolic >= 140 OR diastolic >= 90.")
    exclusions: list[Criterion] = Field(description="Patients meeting ANY of these are removed from the denominator.")
    period_start: str = Field(description="ISO date, inclusive.")
    period_end: str = Field(description="ISO date, exclusive. Normally the as-of date.")
    grouping: Grouping
    codes_used: list[CodeSet]
    assumptions: list[str] = Field(description="Every judgement call: code choices, thresholds, attribution rules.")
    library_metric_id: str | None = Field(description="Id of a saved library metric this reuses, else null.")
