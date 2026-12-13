"""Tool-result rows in the timeline show the full human summary. "...[truncated: N more characters]" is only for
the model's input and never reaches the UI (seen live in the compare_commits verifier row of the env-failure run)."""

import json

from app.agent.graph import UI_PAYLOAD_MAX_CHARS, _parse_tool_text, summarize_result, ui_result
from app.agent.prompts import truncate

MARK = "[truncated:"
# the real message's shape: no green run on the branch, so it was compared with the default branch
NO_GREEN = ("No green run: none of the 0 completed run(s) of this workflow on branch 'env-failure' created before this "
            "run (out of the 100 most recent) concluded success on its latest attempt. There is no window to compare. "
            "Instead, the failing commit was compared with main (this branch has no passing run): default branch "
            "main, 1 commit, 1 file changed.")


def test_a_long_summary_is_shown_in_full():
    assert len(NO_GREEN) > 300
    payload = {"data": {"last_green_run": None, "message": NO_GREEN}}
    assert summarize_result("compare_commits", payload) == NO_GREEN
    assert ui_result("compare_commits", payload)["summary"] == NO_GREEN


def test_the_model_mark_never_reaches_the_ui():
    # a transport error's text is cut for the model; the row and the payload show it without the mark
    payload, _ = _parse_tool_text("not json " + "x" * 900)
    assert MARK in payload["error"]["message"]  # what the model gets
    fields = ui_result("get_test_history", payload)
    assert MARK not in fields["summary"] and MARK not in fields["payload"]
    assert fields["summary"].startswith("tool_error: not json xxx")

    assert truncate("y" * 50, 10).endswith("...[truncated: 40 more characters]")  # the model input is unchanged


def test_a_long_payload_is_shortened_with_a_flag_not_a_mark():
    payload = {"data": {"rows": ["z" * 100] * 40}}
    fields = ui_result("get_test_history", payload)
    assert fields["payload_shortened"] is True and len(fields["payload"]) == UI_PAYLOAD_MAX_CHARS
    assert MARK not in fields["payload"]
    small = ui_result("get_file_snippet", {"data": {"path": "a.py"}})
    assert small["payload_shortened"] is False and json.loads(small["payload"]) == {"data": {"path": "a.py"}}
