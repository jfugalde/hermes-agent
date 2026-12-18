"""A task's ``stop_when`` is advertised as required, reaches the child's prompt, and is optional at runtime."""

import json
from unittest.mock import MagicMock, patch

from agent.delegation_provider import RESERVED_TASK_PARAMETERS
from tools.delegate_tool import DELEGATE_TASK_SCHEMA, _build_children
from tools.delegate_tool_tasks import append_stop_condition


def _context_given_to_child(task):
    route = MagicMock(error=None, creds={"model": "m"})
    route.report.return_value = None
    with patch("tools.delegate_tool._build_child_preserving_parent_tools", return_value=MagicMock()) as build, \
            patch("tools.delegate_tool._route_overrides", return_value={}), \
            patch("tools.delegate_tool.pin_child_service_tier"):
        _, err = _build_children([task], [None], [route], top_role="leaf", max_iterations=5,
                                 parent_agent=MagicMock(), live_deleg_id=None, live_writers=[])
    assert err is None
    return build.call_args.kwargs["context"]


def test_schema_asks_for_it_and_backends_accept_it():
    item = DELEGATE_TASK_SCHEMA["parameters"]["properties"]["tasks"]["items"]
    assert "stop_when" in item["properties"] and "stop_when" in item["required"]
    assert "stop_when" in RESERVED_TASK_PARAMETERS
    json.dumps(item)


def test_it_ends_the_childs_context():
    context = _context_given_to_child({"goal": "Fix the parser", "context": "Repo: /x", "stop_when": "tests pass"})
    assert context.startswith("Repo: /x\n\nSTOP WHEN: tests pass\n")


def test_a_task_without_it_is_unchanged():
    assert _context_given_to_child({"goal": "Fix the parser", "context": "Repo: /x "}) == "Repo: /x "
    assert append_stop_condition(None, "  ") is None
    assert append_stop_condition(None, "done").startswith("STOP WHEN: done")
