"""Static accounts for private pilot deployments. No client-supplied owner or grants."""

from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated

from pydantic import Field, TypeAdapter, ValidationError

from .budget import StrictModel
from .retrieval import Scope
from .skills import DEFAULT_ACCESS

Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9._-]{1,64}$")]


class Account(StrictModel):
    tenant: Identifier
    user: Identifier
    token_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    skills: frozenset[Identifier]
    grade: Identifier = "staff"
    documents: frozenset[Identifier] = frozenset()


@dataclass
class Directory:
    owners: dict[str, str]
    grants: dict[str, frozenset[str]]
    scopes: dict[str, Scope]

    def lookup(self, token: str) -> str | None:
        return self.owners.get(sha256(token.encode()).hexdigest())

    @classmethod
    def load(cls, raw: str):
        try:
            users = TypeAdapter(list[Account]).validate_json(raw)
        except ValidationError:
            raise ValueError("Invalid TRAVEL_ACCOUNTS configuration") from None
        if not users:
            raise ValueError("Empty TRAVEL_ACCOUNTS configuration")
        directory = cls({}, {}, {})
        for user in users:
            owner = f"{user.tenant}:{user.user}"
            if owner in directory.grants or user.token_sha256 in directory.owners:
                raise ValueError("Duplicate owner or credential")
            if not user.skills <= DEFAULT_ACCESS:
                raise ValueError("Unknown skill")
            directory.owners[user.token_sha256] = owner
            directory.grants[owner] = user.skills
            if "policy_query" in user.skills:
                if not user.documents:
                    raise ValueError("Policy access requires explicit documents")
                directory.scopes[owner] = Scope(
                    tenant=user.tenant, grade=user.grade, documents=user.documents
                )
        return directory
