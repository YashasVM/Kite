"""Tests for Kite's Hermes-derived persistent context & memory harness."""

from __future__ import annotations

from skydive.brain.codex_pool import parse_action
from skydive.context import ContextHarness


def test_parse_mem_actions():
    assert parse_action(["mem", "add", "Use Ctrl+L in Zen"]) == ["mem", "add", "Use Ctrl+L in Zen"]
    assert parse_action(["mem", "user", "Prefer workspace 2 for browser"]) == [
        "mem",
        "user",
        "Prefer workspace 2 for browser",
    ]
    assert parse_action(["mem", "patch", "Chrome", "Zen Browser"]) == ["mem", "patch", "Chrome", "Zen Browser"]
    assert parse_action(["mem", "remove", "Chrome"]) == ["mem", "remove", "Chrome"]
    assert parse_action(["mem", "user", "remove", "workspace 2"]) == ["mem", "user", "remove", "workspace 2"]


def test_kite_hermes_persists_across_restarts_and_links_corrections(tmp_path):
    h1 = ContextHarness.in_data_dir(tmp_path, session_id="kite_1")
    h1.start_run("open browser", mode="luna", app="zen", platform="linux", origin="user")
    assert h1.handle_memory_command(action="add", target="user", content="Always open Zen on workspace 2").success
    h1.record_turn(1, actions=['["app","chromium",null]'], refusals=[], app="chromium")
    h1.finish_run(status="stopped", summary="user emergency stop", takeovers=1, turns=1, commands=1, app="chromium")
    h1.close()

    # Restart Kite (new ContextHarness reading same ~/.kite dir).
    h2 = ContextHarness.in_data_dir(tmp_path, session_id="kite_2")
    h2.start_run("no, I meant Zen Browser on workspace 2", mode="luna", app="zen", platform="linux", origin="user")
    mem_block = h2.prompt_memory_block_raw()
    recall_block = h2.prompt_recall_block()
    assert "Always open Zen on workspace 2" in mem_block
    assert "IMPORTANT — Prior run context / correction signal:" in recall_block
    assert "open browser" in recall_block
    h2.finish_run(status="done", summary="Opened Zen on workspace 2", turns=1, commands=1, app="zen")

    # Next run sees the verified correction linked to the earlier mistake.
    h2.start_run("open browser again", mode="luna", app="zen", platform="linux", origin="user")
    assert "Superseded by verified fix:" in h2.prompt_recall_block()
    h2.close()
