"""Relationships (incl. debts) changed by the typed outcome (K3 replacement for the Scribe writer).

The outcome sees the current relationships among the people here as refs ``R1..Rn`` and starts a
new one between two cast IDs, or revises/ends one by ref. Publication records each change as an
accepted proposal owned by the turn response, so undo and replay treat it like every other
published memory, and prose never writes a relationship.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.repositories.proposed_change_repo import ProposedChangeRepository
from app.db.tables import Entity, ProposedChange, RelationshipAssertion
from app.models.proposed_change import ChangeType, ProposalAction, ProposedChangeCreate
from app.models.turn_authority import TurnAuthority
from app.services.canon_applier import CanonApplier

RELATION_CATALOG_LIMIT = 24
_OPERATION = {"new": "assert", "revise": "revise", "end": "retract"}


async def relationship_catalog(session: AsyncSession, campaign_id: UUID, people: set[str]) -> dict[str, dict]:
    if not people:
        return {}
    rows = list((await session.execute(
        select(RelationshipAssertion).where(
            RelationshipAssertion.campaign_id == str(campaign_id), RelationshipAssertion.is_current.is_(True),
            or_(RelationshipAssertion.subject_id.in_(people), RelationshipAssertion.object_id.in_(people)),
        ).order_by(RelationshipAssertion.valid_from.desc(), RelationshipAssertion.id).limit(RELATION_CATALOG_LIMIT)
    )).scalars())
    ids = {row.subject_id for row in rows} | {row.object_id for row in rows}
    names = dict((await session.execute(select(Entity.id, Entity.canonical_name).where(Entity.id.in_(ids)))).all())
    return {
        f"R{index}": {
            "id": row.id, "subject_id": row.subject_id, "object_id": row.object_id,
            "subject": names.get(row.subject_id, "?"), "object": names.get(row.object_id, "?"),
            "relation_type": row.relation_type, "description": row.description,
        }
        for index, row in enumerate(reversed(rows), start=1)
    }


async def record_relationship_changes(session: AsyncSession, authority: TurnAuthority, assistant_turn_id: UUID) -> int:
    # Old rows had random projection IDs. A legacy target keeps its original
    # replay semantics; new assertions and their revisions use proposal IDs.
    targets = {str(c.relationship_id) for c in authority.relationship_changes if c.relationship_id}
    row = RelationshipAssertion
    current = {
        (rid, subject, obj): proposal_id
        for rid, subject, obj, proposal_id in await session.execute(
            select(row.id, row.subject_id, row.object_id, ProposedChange.id)
            .outerjoin(ProposedChange, row.id == ProposedChange.id)
            .where(row.campaign_id == str(authority.campaign_id), row.is_current.is_(True),
                   row.id.in_(targets))
        )
    } if targets else {}
    proposals = []
    for change in authority.relationship_changes:
        if not change.subject_id or not change.object_id:
            continue  # a newcomer who did not materialize has no bond
        key = (str(change.relationship_id), str(change.subject_id), str(change.object_id))
        if change.op != "new" and key not in current:
            continue  # stale, already consumed or unrelated target
        keyed = change.op == "new" or current.pop(key) is not None
        proposals.append(ProposedChangeCreate(change_type=ChangeType.RELATIONSHIP, payload={
            "subject_id": str(change.subject_id), "object_id": str(change.object_id),
            "relation_type": change.relation_type, "description": change.description,
            "_canon": {"owner": "turn_response", "authority": "turn_outcome",
                       "operation": _OPERATION[change.op],
                       "assertion_identity": "proposal" if keyed else "legacy",
                       "relationship_id": str(change.relationship_id) if change.relationship_id else None},
        }))
    repo = ProposedChangeRepository(session)
    for proposal in await repo.create_batch(assistant_turn_id, proposals):
        await CanonApplier(session).apply(authority.campaign_id, ChangeType.RELATIONSHIP,
                                         proposal.payload, assistant_turn_id, proposal_id=proposal.id)
        await repo.resolve(proposal.id, ProposalAction(status="accepted"))
    return len(proposals)


__all__ = ["RELATION_CATALOG_LIMIT", "record_relationship_changes", "relationship_catalog"]
