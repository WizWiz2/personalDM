
from app.services.turn_planner import TurnPlan


def _base_plan(**updates):
    data = {
        "player_intent": "Игрок идёт в таверну.",
        "resolution": "observation",
        "observable_consequences": [],
        "character_beats": [],
        "new_fact_candidates": [],
        "narration_guidance": [],
        "ending_hook": "",
    }
    data.update(updates)
    return data


def test_transition_label_without_structure_is_not_a_move():
    plan = TurnPlan.model_validate(_base_plan(resolution="transition"))
    assert plan.resolution == "uncertain" and not plan.scene_transition.required


def test_transition_resolution_accepts_materializable_location():
    plan = TurnPlan.model_validate(
        _base_plan(
            resolution="transition",
            scene_transition={
                "required": True,
                "transition_type": "location_transition",
                "destination_location": "Гнилой фонарь",
            },
        )
    )
    assert plan.scene_transition.required is True
    assert plan.scene_transition.destination_location == "Гнилой фонарь"