import json
from uuid import UUID

from app.models.item_state import ItemStateSnapshot
from app.models.turn import ChatMessage
from app.services.prompt_policy import CURRENT_PROMPT_POLICY

NARRATOR_EXECUTION_BOUNDARY = (
    "\nYou are the omniscient narrator. Respect every character card, "
    "capability, limitation, owned item and current location. Resolve the "
    "already resolved action with its concrete consequence from executed receipts. "
    "The current snapshot is AFTER execution, not a reason to re-evaluate or refuse "
    "an act that has already completed. Do not invent a "
    "successful ability, item custody change or travel absent from structured state.\n"
    "Прямо разреши текущую попытку через её наблюдаемое последствие и реакцию мира. "
    "Дай игроку понятную ситуацию для следующего решения. Чередуй напряжение "
    "и спокойные обмены; не добавляй угрозу, улику или препятствие ради обязательной "
    "новизны. Не пересказывай уже установленное и не управляй героем игрока."
)

SCENE_RENDERER_RULES = (
    "Hard rules: characters absent from the physically-present list are not in "
    "the scene unless an approved introduction or arrival places them here. "
    "Travel between locations, time transitions, new usable routes, significant "
    "plot objects and custody changes require their approved structured outcomes. "
    "Ordinary background details, sensory atmosphere, dialogue, gestures and "
    "movement within this location are allowed when consistent with established facts.\n"
    "Текущее место героя — только Location path. Не возвращай тело на более "
    "раннюю точку и не объявляй новое место, если structured transition этого "
    "не сделал. Если игрок спрашивает одно значение, назови ровно одно или "
    "скажи, что разобрать нельзя. Не перечисляй варианты.\n"
)


def planning_context(messages: list[ChatMessage]) -> str:
    """Keep campaign evidence without the renderer's conflicting prose-only contract.

    The same compiled context is used before and after planning. Instructions such as
    'never expose UUIDs' apply to published fiction, but inventory planning requires UUIDs.
    """
    if not messages:
        return ""
    context = messages[0].content
    for renderer_policy in (
        CURRENT_PROMPT_POLICY.narrator_surface_contract,
        NARRATOR_EXECUTION_BOUNDARY,
        SCENE_RENDERER_RULES,
    ):
        context = context.replace(renderer_policy, "")
    # Persona is explicitly style-only. Feeding it to outcome resolution both wastes the
    # control window and lets a severe master's voice masquerade as an in-world obstacle.
    marker = "[GAME MASTER PERSONA — style only, not world facts]"
    start = context.find(marker)
    if start >= 0:
        end = context.find("\n[", start + len(marker))
        context = context[:start] + (context[end:] if end >= 0 else "")
    return context


def intent_reference_context(messages: list[ChatMessage]) -> str:
    """Intent extraction needs referents, not scene goals, obstacles or narrator policy.

    Feeding world-resolution instructions to this phase causes attempted moves to be dropped or
    reclassified as interactions before the route compiler can evaluate them.
    """
    context = planning_context(messages)
    prefixes = (
        "Location path:",
        "World time:",
        "Physically present characters:",
        "Present witness roles:",
        "Objects physically here:",
        "Player-owned items:",
        "Registered items:",
        "Controlled character:",
    )
    catalog = intent_item_catalog(messages)
    if catalog is not None:
        prefixes = ("Location path:", "World time:", "Physically present characters:", "Present witness roles:", "Controlled character:")
    lines = [line for line in context.splitlines() if line.startswith(prefixes)]
    if catalog:
        lines.append("[ITEM REFERENCES: held by player / here unowned / other registered]")
        for ref, item in catalog.items():
            facts = item.model_dump(include={"name", "quantity", "placement_detail", "owner_name",
                                             "location_name", "owner_location_name"}, exclude_none=True)
            lines.append(ref + " " + json.dumps(facts, ensure_ascii=False, separators=(",", ":")))
    return "\n".join(lines) if lines else context


def action_reference_catalog(messages: list[ChatMessage], prefix: str) -> dict[str, str]:
    """Read UUID/name pairs from engine-owned reference lines, never from player prose."""
    references: dict[str, str] = {}
    for message in messages:
        if message.role != "system":
            continue
        for line in message.content.splitlines():
            if not line.startswith(prefix):
                continue
            for entry in line[len(prefix):].split(","):
                name, marker, suffix = entry.strip().rpartition(" [id=")
                reference_text, closing, _detail = suffix.partition("]")
                if not marker or not closing:
                    continue
                try:
                    reference = str(UUID(reference_text))
                except ValueError:
                    continue
                references[reference] = name
    return references


ITEM_POSITIONS_HEADER = "[CURRENT ITEM POSITIONS — executor-owned, override old prose]"


def item_reference_states(messages: list[ChatMessage]):
    """Read engine-owned JSON snapshots; None distinguishes absent legacy catalogs."""
    states = None
    for message in messages:
        if message.role != "system":
            continue
        reading = False
        for line in message.content.splitlines():
            if line == ITEM_POSITIONS_HEADER:
                states = []
                reading = True
            elif reading:
                if not line.startswith("{"):
                    reading = False
                    continue
                states.append(ItemStateSnapshot.model_validate(json.loads(line)))
    return states


def controlled_id(messages: list[ChatMessage]) -> str | None:
    return next((
        line.removeprefix("Controlled character:").strip()
        for message in messages if message.role == "system" for line in message.content.splitlines()
        if line.startswith("Controlled character:")
    ), None)


def intent_item_catalog(messages: list[ChatMessage]) -> dict[str, ItemStateSnapshot] | None:
    """One local reference per live snapshot. Other items remain addressable for travel attempts."""
    states = item_reference_states(messages)
    if states is None:
        return None
    player = controlled_id(messages)
    here = action_reference_catalog(messages, "Objects physically here:")
    catalog = {}
    for index, state in enumerate(states, start=1):
        if state.owner_id and str(state.owner_id) == player:
            scope = "held"
        elif state.owner_id is None and str(state.item_id) in here:
            scope = "here"
        else:
            scope = "other"
        catalog[f"{scope}:{index}"] = state
    return catalog


def outcome_reference_context(messages: list[ChatMessage]) -> str:
    """World evidence without transient texture or duplicated execution instructions.

    These are compiler-owned section boundaries, not lexical classification of player prose.
    Campaign agreements, character cards, scene facts and exact entity IDs remain evidence.
    """
    context = planning_context(messages)
    for marker in ("[Recent Scene Texture — transient, non-canon]", "[Progress Watchdog]"):
        start = context.find(marker)
        if start >= 0:
            end = context.find("\n[", start + len(marker))
            context = context[:start] + (context[end:] if end >= 0 else "")
    marker = "Planner inventory contract:\n"
    start = context.find(marker)
    if start >= 0:
        end = context.find("\n[", start + len(marker))
        context = context[:start] + (context[end:] if end >= 0 else "")
    omitted = ("Style instructions:",)
    if ITEM_POSITIONS_HEADER in context:
        # The typed snapshots already carry every registered item's ID and name.
        omitted += ("Registered items:",)
    return "\n".join(line for line in context.splitlines() if not line.startswith(omitted)).strip()
