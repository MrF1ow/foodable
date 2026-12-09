"""The ``rules`` contract: tool arguments, the recorded tool specs, the REST shapes.

The ``*_SPEC`` constants are what the TypeScript server advertised for each tool
(the recorded goldens), kept verbatim; the parity list check holds them to the recording.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel

from foodable_api.core.js_text import PostgresText
from foodable_api.core.mcp import tool_spec
from foodable_api.core.tool_context import ToolArgs
from foodable_api.core.zod import ZodString

type AllergenCode = Literal[
    "peanut",
    "tree_nut",
    "milk",
    "egg",
    "wheat",
    "soy",
    "fish",
    "shellfish",
    "sesame",
    "other",
]

type NonEmpty = Annotated[str, ZodString(min=1)]

# ---- tool arguments


class GetHouseholdRulesArgs(ToolArgs):
    pass


class StoreRuleIn(ToolArgs):
    store_id: str
    body: NonEmpty


class AllergenIn(ToolArgs):
    allergen: AllergenCode
    other_label: str | None = None


class PersonRulesIn(ToolArgs):
    user_id: str
    rules: list[NonEmpty] | None = None
    allergens: list[AllergenIn] | None = None
    dislikes: list[NonEmpty] | None = None


class SetHouseholdRulesArgs(ToolArgs):
    store_rules: list[StoreRuleIn] | None = None
    person: list[PersonRulesIn] | None = None


# ---- shared by the tools and REST


class RuleBody(BaseModel):
    id: str
    body: str


class StoreRuleOut(BaseModel):
    store_id: str
    store_name: str
    id: str
    body: str


class AllergenOut(BaseModel):
    allergen: AllergenCode
    other_label: str | None


class PersonRulesOut(BaseModel):
    user_id: str
    display_name: str
    rules: list[RuleBody]
    allergens: list[AllergenOut]
    dislikes: list[str]


class HouseholdRules(BaseModel):
    store_rules: list[StoreRuleOut]
    person: list[PersonRulesOut]


class Added(BaseModel):
    store_rules: int = 0
    person_rules: int = 0
    allergens: int = 0
    dislikes: int = 0


class RuleCreate(BaseModel):
    body: PostgresText


class AllergenCreate(BaseModel):
    allergen: AllergenCode
    other_label: PostgresText | None = None


class DislikeCreate(BaseModel):
    display_name: PostgresText


class StoreRule(BaseModel):
    """A store rule as written (``store_rules``)."""

    id: str
    household_id: str
    store_id: str
    body: str
    sort_order: int


class PersonRule(BaseModel):
    """A person's rule as written (``person_rules``)."""

    id: str
    household_id: str
    user_id: str
    body: str
    sort_order: int


class Allergen(BaseModel):
    """A person's allergen as written (``member_allergens``)."""

    id: str
    household_id: str
    user_id: str
    allergen: AllergenCode
    other_label: str | None


class Dislike(BaseModel):
    """A food a person dislikes, as written (``member_dislikes``)."""

    id: str
    household_id: str
    user_id: str
    display_name: str


type PersonRowKind = Literal["rules", "allergens", "dislikes"]

# ---- the recorded tool specs


_GET_HOUSEHOLD_RULES_SCHEMAS: dict[str, Any] = {
    "inputSchema": {"type": "object", "properties": {}},
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "store_rules": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "store_id": {"type": "string"},
                        "store_name": {"type": "string"},
                        "id": {"type": "string"},
                        "body": {"type": "string"},
                    },
                    "required": ["store_id", "store_name", "id", "body"],
                    "additionalProperties": False,
                },
            },
            "person": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "user_id": {"type": "string"},
                        "display_name": {"type": "string"},
                        "rules": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "id": {"type": "string"},
                                    "body": {"type": "string"},
                                },
                                "required": ["id", "body"],
                                "additionalProperties": False,
                            },
                        },
                        "allergens": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "allergen": {"type": "string"},
                                    "other_label": {"type": ["string", "null"]},
                                },
                                "required": ["allergen", "other_label"],
                                "additionalProperties": False,
                            },
                        },
                        "dislikes": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": [
                        "user_id",
                        "display_name",
                        "rules",
                        "allergens",
                        "dislikes",
                    ],
                    "additionalProperties": False,
                },
            },
        },
        "required": ["store_rules", "person"],
        "additionalProperties": False,
    },
}
GET_HOUSEHOLD_RULES_SPEC = tool_spec(
    "get_household_rules",
    title="Get Household Rules",
    description="List store rules plus each member's free-text rules, allergens, and dislikes. Honor these as constraints before proposing grocery lines, recipes, or meals.",
    annotations={
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    household=_GET_HOUSEHOLD_RULES_SCHEMAS,
    user=_GET_HOUSEHOLD_RULES_SCHEMAS,
)


_SET_HOUSEHOLD_RULES_SCHEMAS: dict[str, Any] = {
    "inputSchema": {
        "type": "object",
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {
            "store_rules": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "store_id": {"type": "string"},
                        "body": {"type": "string", "minLength": 1},
                    },
                    "required": ["store_id", "body"],
                },
            },
            "person": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "user_id": {"type": "string"},
                        "rules": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                        },
                        "allergens": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "allergen": {
                                        "type": "string",
                                        "enum": [
                                            "peanut",
                                            "tree_nut",
                                            "milk",
                                            "egg",
                                            "wheat",
                                            "soy",
                                            "fish",
                                            "shellfish",
                                            "sesame",
                                            "other",
                                        ],
                                    },
                                    "other_label": {"type": "string"},
                                },
                                "required": ["allergen"],
                            },
                        },
                        "dislikes": {
                            "type": "array",
                            "items": {"type": "string", "minLength": 1},
                        },
                    },
                    "required": ["user_id"],
                },
            },
        },
    },
    "outputSchema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "added": {
                "type": "object",
                "properties": {
                    "store_rules": {"type": "number"},
                    "person_rules": {"type": "number"},
                    "allergens": {"type": "number"},
                    "dislikes": {"type": "number"},
                },
                "required": ["store_rules", "person_rules", "allergens", "dislikes"],
                "additionalProperties": False,
            }
        },
        "required": ["added"],
        "additionalProperties": False,
    },
}
SET_HOUSEHOLD_RULES_SPEC = tool_spec(
    "set_household_rules",
    title="Set Household Rules",
    description="Add store rules and/or per-person rules, allergens, and dislikes. Each array item is appended (it does not replace the existing list). Pass store_rules and/or person; omit a nested field to leave that list unchanged.",
    annotations={
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    household=_SET_HOUSEHOLD_RULES_SCHEMAS,
    user=_SET_HOUSEHOLD_RULES_SCHEMAS,
)
