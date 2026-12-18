"""A task's ``done_when`` is advertised as required, reaches the child's prompt, and is optional at runtime."""

import json
from unittest.mock import MagicMock, patch

from tools.delegate_tool import DELEGATE_TASK_SCHEMA, _build_children
from tools.delegate_tool_routes import resolve_task_routes
from tools.delegate_tool_tasks import _normalize_task_list, append_done_check


def _context_given_to_child(task, schema=None):
    route = MagicMock(error=None, creds={"model": "m"})
    route.report.return_value = None
    with patch("tools.delegate_tool._build_child_preserving_parent_tools", return_value=MagicMock()) as build, \
            patch("tools.delegate_tool._route_overrides", return_value={}), \
            patch("tools.delegate_tool.pin_child_service_tier"):
        _, err = _build_children([task], [schema], [route], top_role="leaf", max_iterations=5,
                                 parent_agent=MagicMock(), live_deleg_id=None, live_writers=[])
    assert err is None
    return build.call_args.kwargs["context"]


def test_schema_asks_for_it_and_backends_accept_it():
    item = DELEGATE_TASK_SCHEMA["parameters"]["properties"]["tasks"]["items"]
    assert "done_when" in item["properties"] and "done_when" in item["required"]
    json.dumps(item)
    agent = MagicMock(_delegation_backend=None)
    with patch("agent.delegation_backends.pinned_backend", return_value=None), \
            patch("tools.delegate_tool_routes._route_to_task_route", return_value=MagicMock(error=None)):
        routes, err = resolve_task_routes([{"goal": "g", "done_when": "tests pass"}, {"goal": "g", "made_up": "x"}], {}, agent)
    assert err is None and routes[0].error is None and "made_up" in routes[1].error


def test_it_ends_the_childs_context():
    task = {"goal": "Fix the parser", "context": "Repo: /x", "done_when": "tests pass"}
    assert _context_given_to_child(task).startswith("Repo: /x\n\nDONE WHEN: tests pass\n")
    both = _context_given_to_child(task, {"type": "object"})
    assert both.index("OUTPUT CONTRACT") < both.index("DONE WHEN")


def test_a_task_without_it_is_unchanged():
    assert _context_given_to_child({"goal": "Fix the parser", "context": "Repo: /x "}) == "Repo: /x "
    assert append_done_check(None, "  ") is None
    assert append_done_check(None, "done").startswith("DONE WHEN: done")


def test_a_condition_that_is_not_text_is_refused():
    _, err = _normalize_task_list(None, None, [{"goal": "Fix the parser in x.py", "done_when": {"a": 1}}], None, "leaf", 3)
    assert "'done_when' must be a string" in err
