"""Sourced conversation evidence committed atomically with publication, independent of Scribe."""
from app.db.repositories.proposed_change_repo import ProposedChangeRepository
from app.models.proposed_change import ChangeType, ProposalAction, ProposedChangeCreate
from app.services.canon_applier import CanonApplier


async def remember_published_speech(session, authority, assistant, contract, beat, present_ids):
    if not authority.player_character_id:
        return
    player = authority.player_character_id
    proposals = []

    def heard(listener, speaker, text):
        proposals.append(ProposedChangeCreate(change_type=ChangeType.KNOWLEDGE, payload={
            "recipient_id": str(listener), "source_character_id": str(speaker),
            "proposition": text, "status": "known", "confidence": 1.0,
            "_canon": {"owner": "turn_response", "authority": "character_claim", "evidence": text},
        }))

    # Hearing a claim is durable. It neither proves the claim nor executes the requested act.
    # Without a typed speech timestamp, do not assign pre-travel words to a new
    # destination cast. Stationary dialogue has an unambiguous listener frame.
    stationary = not any(step.get("action_type") == "movement" and step.get("status") == "completed"
                         for step in authority.executed_steps())
    for text in (contract.get("spoken_contributions") or []) if stationary else []:
        if text and text in authority.player_input:
            for listener in present_ids:
                if str(listener) != str(player):
                    heard(listener, player, text)
    # What present NPCs saw happen is the typed outcome, never the prose: executed world steps,
    # observable consequences and facts this turn established in front of them.
    witness_results = [r for r in authority.information_results if r.source == "witness"]
    # A privately read document is not testimony or a room-wide witnessed fact.
    # The executor owns the content; only typed spoken contributions can establish hearing.
    readings = {r.action_index for r in authority.information_results if r.source == "document"}
    records = {f"{i.name}: {i.revealed_content}" for i in authority.item_states
               if i.content_source_step_id and i.revealed_content}
    doc_steps = {step.get("step_index", idx) for idx, step in
                 enumerate((authority.action_sequence or {}).get("steps") or [])
                 if (step.get("source_action_index") in readings or step.get("observable_outcome") in records)
                 and step.get("action_type") in {"observation", "interaction"}}
    if stationary:
        seen = [step["outcome"] for step in authority.executed_steps()
                if step["status"] == "completed" and step["action_type"] != "observation"
                and step["step_index"] not in doc_steps and step["outcome"]]
        # Generic consequences have no source, and on inquiry turns a model may
        # repeat rejected testimony there as if it were an independent observation.
        # The executed receipts and typed facts still carry actual world effects.
        if not witness_results and not readings and not doc_steps:
            seen += list(authority.observable_consequences)
        seen += [f"{fact.subject_name}: {fact.value}" for fact in authority.established_facts]
        for text in dict.fromkeys(item for item in seen if item):
            for listener in present_ids:
                if str(listener) != str(player):
                    proposals.append(ProposedChangeCreate(change_type=ChangeType.KNOWLEDGE, payload={
                        "recipient_id": str(listener), "source_character_id": None,
                        "proposition": text, "status": "known", "confidence": 1.0,
                        "_canon": {"owner": "turn_response", "authority": "witnessed", "evidence": text},
                    }))
    # Each successfully bound witness result is a character claim, never a
    # witnessed objective fact. Physical cast IDs distinguish homonyms; do not
    # recover an identity from a display label or infer listeners after travel.
    cast = authority.physical_cast
    current = {str(person.id) for person in cast if not person.before_departure} if cast is not None else {
        str(listener) for listener in present_ids
    }
    departing = {str(person.id) for person in (cast or []) if person.before_departure}
    for result in witness_results:
        if result.status != "answered" or not result.speaker_id or not result.speaker_name:
            continue
        speaker = str(result.speaker_id)
        if speaker == str(player):
            continue
        if result.before_departure:
            if speaker not in departing:
                continue
        elif speaker not in current:
            continue
        listeners = {str(player)}
        if stationary and not result.before_departure:
            listeners |= current
        for listener in sorted(listeners - {speaker}):
            heard(listener, speaker, result.detail)

    # The granted beat certifies its speaker and exact span, with no second inference call.
    if (beat and beat.kind in {"speech", "refusal"} and authority.beat_owner_id
            and beat.cast_id == str(authority.beat_owner_id) and beat.evidence in assistant.content):
        heard(player, authority.beat_owner_id, beat.evidence)
    repo = ProposedChangeRepository(session)
    for proposal in await repo.create_batch(assistant.id, proposals):
        await CanonApplier(session).apply(authority.campaign_id, ChangeType.KNOWLEDGE,
                                         proposal.payload, assistant.id, proposal_id=proposal.id)
        await repo.resolve(proposal.id, ProposalAction(status="accepted"))
