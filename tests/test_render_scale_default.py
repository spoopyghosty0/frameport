"""Settings → Render resolution: a default resolution scale for every game whose recipe sets none (GitHub #685)."""
from types import SimpleNamespace

import flet as ft
import pytest
from test_controller_preferences import Target, store, walk
from test_game_update import game_and_dep, installed_agent

from frameport.core import controllers, library
from frameport.core.events import Reporter
from frameport.game_update import configuration, configuration_fingerprint, plan_update
from frameport.install.installer import configuration_args, install_context
from frameport.patches.frame.adapter import settings_text
from frameport.ui.views import adapter_dialog as ad
from frameport.ui.views.settings import SettingsView


@pytest.mark.parametrize(("stored", "expected"), [(None, 1.0), (1.5, 1.5), ("1.3", 1.3), (1.26, 1.3), (5, 1.0),
                                                  ("big", 1.0), (0.4, 1.0), (2.0, 2.0)])
def test_scale_default_is_read_safely(stored, expected):
    if stored is not None:
        library.set_setting("render.scale", stored)
    assert controllers.scale_default() == expected


@pytest.mark.parametrize("recipe_scale", [None, 0.8, 1.0])
def test_default_applies_unless_the_recipe_sets_a_scale(recipe_scale):
    library.set_setting("render.scale", 1.5)
    patches = {"frame.adapter": {}}
    if recipe_scale is not None:  # a catalog recipe's value or the player's own per-game value
        patches["adapter.scale"] = {"value": recipe_scale}
    game = store(patches)
    recipe = library.recipe_from_dict(game["recipe"])
    expected = 1.5 if recipe_scale is None else recipe_scale
    assert controllers.effective_adapter_settings(recipe.patches)["scale"] == expected
    assert install_context(recipe).adapter_settings["scale"] == expected
    args = configuration_args(game, recipe)
    assert args["settings"]["scale"] == expected
    assert f"scale={expected}\n".encode() in settings_text(recipe.patches)
    assert ad.recipe_values(game)["scale"] == expected
    # the recorded configuration stays preference-free: changing the default doesn't make games outdated
    assert args["configuration"]["settings"]["scale"] == (recipe_scale or 1.0)


def test_changing_the_default_marks_no_game_outdated():
    game, dep = game_and_dep()
    config = configuration_fingerprint(game["recipe"])
    for scale in (1.5, 0.7, 1.0):
        library.set_setting("render.scale", scale)
        assert configuration_fingerprint(game["recipe"]) == config
        assert not plan_update(game, dep).changed


def test_live_push_of_the_default_keeps_the_game_current(monkeypatch, tmp_path):
    library.set_setting("render.scale", 1.5)
    game, _ = game_and_dep()
    game["recipe"]["patches"].pop("adapter.scale", None)
    package = game["package"]
    agent, _, record = installed_agent(monkeypatch, tmp_path)
    record.update(configuration=configuration(game["recipe"], package),
                  configuration_fp=configuration_fingerprint(game["recipe"], package))
    agent.write_deployment(package, record)
    agent.cmd_set_settings({"package": package, "settings": {"scale": 1.5, "quest_buttons": 2}})
    assert not plan_update(game, agent.deployment(package)).changed
    library.set_setting("render.scale", 1.3)  # a new default not applied yet: a configuration-only update
    plan = plan_update(game, agent.deployment(package))
    assert plan.configure and not plan.rebuild
    library.set_setting("render.scale", 1.5)
    # a game with its own scale must match exactly
    game["recipe"]["patches"]["adapter.scale"] = {"value": 1.2}
    assert plan_update(game, agent.deployment(package)).configure


def test_saving_game_settings_follows_the_default_while_equal():
    library.set_setting("render.scale", 1.5)
    game = store()
    ad.save_to_recipe(game["package"], ad.recipe_values(game))
    assert "adapter.scale" not in library.game(game["package"])["recipe"]["patches"]  # unchanged: still inherits
    values = ad.recipe_values(game)
    values["scale"] = 1.0  # the game's own resolution, below the default: kept per game
    ad.save_to_recipe(game["package"], values)
    assert library.game(game["package"])["recipe"]["patches"]["adapter.scale"] == {"value": 1.0}
    values["scale"] = 1.5
    ad.save_to_recipe(game["package"], values)
    assert "adapter.scale" not in library.game(game["package"])["recipe"]["patches"]


def test_without_a_default_game_settings_save_as_before():
    game = store({"frame.adapter": {}, "adapter.scale": {"value": 0.8}})
    values = ad.recipe_values(game)
    ad.save_to_recipe(game["package"], values)
    assert library.game(game["package"])["recipe"]["patches"]["adapter.scale"] == {"value": 0.8}
    values["scale"] = 1.0
    ad.save_to_recipe(game["package"], values)
    assert "adapter.scale" not in library.game(game["package"])["recipe"]["patches"]


def test_apply_scale_default_skips_own_values_and_other_kinds():
    library.set_setting("render.scale", 1.4)
    store({"frame.adapter": {}, "adapter.scale": {"value": 0.8}})
    library.upsert_game("flat", analysis={"extra": {"vr_kind": "none"}})
    target = Target([{"package": "test.quest"}, {"package": "inherited"}, {"package": "flat"},
                     {"package": "rift", "kind": "pcvr"}, {"package": "linux", "kind": "linux"},
                     {"package": "remote-own", "recipe": {"patches": ["adapter.scale"]}}])
    assert controllers.apply_scale_default(target, Reporter()) == ["inherited"]
    assert target.calls == [("inherited", {"scale": 1.4})]


def test_settings_section_saves_the_default():
    library.set_setting("render.scale", 1.2)
    controls = list(walk(SettingsView(SimpleNamespace(frame_state="none")).render_resolution()))
    slider = next(c for c in controls if isinstance(c, ft.Slider))
    assert slider.value == 1.2 and slider.min == 0.5 and slider.max == 2.0 and slider.divisions == 15
    slider.on_change_end(SimpleNamespace(control=SimpleNamespace(value=1.6000001)))
    assert library.setting("render.scale") == 1.6 and controllers.scale_default() == 1.6
    assert any(isinstance(c, ft.Text) and c.value == "1.6×" for c in controls)
