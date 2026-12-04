"""通过 CLI 入口验证线程与回合档位的 RPC 参数。"""

import runpy
from pathlib import Path
from unittest.mock import Mock, patch

import pytest


CLI = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin" / "decodex"))


@pytest.mark.parametrize(
    ("flags", "thread_tier", "turn_override"),
    [
        ([], "default", {}),
        (["--fast"], "priority", {}),
        (["--fast-once"], "default", {"serviceTierForTurn": "priority"}),
        (["--service-tier", "fast"], "priority", {}),
    ],
)
def test_start_sends_thread_and_turn_service_tiers(flags, thread_tier, turn_override):
    '''
    从真实参数解析入口执行 start，检查新线程和首轮的档位请求。
    输入为档位旗标及预期参数。输出为 RPC 断言。
    '''
    args = CLI["build_parser"]().parse_args(
        ["start", "--host", "local", "--prompt", "Begin", "--no-watch", *flags]
    )
    client = Mock()
    client.request.side_effect = [
        {"thread": {"id": "thread"}, "serviceTier": thread_tier},
        {},
        {"turn": {"id": "turn"}},
    ]

    with patch.dict(
        args.func.__globals__,
        resolve_project_dir=Mock(return_value=("/project", "project")),
        AppServerClient=Mock(return_value=client),
        record_service_tiers=Mock(return_value={}),
        emit_json=Mock(),
    ):
        args.func(args)

    (start_method, start_params), _, (turn_method, turn_params) = [
        request.args for request in client.request.call_args_list
    ]
    assert start_method == "thread/start"
    assert start_params["serviceTier"] == thread_tier
    assert turn_method == "turn/start"
    assert {key: value for key, value in turn_params.items() if key.startswith("serviceTier")} == turn_override


def test_steer_without_flags_preserves_thread_service_tier():
    '''
    模拟向空闲 Fast 线程发送引导，检查配置更新与新回合请求。
    输入为无档位旗标的 steer。输出为 RPC 和回读档位断言。
    '''
    args = CLI["build_parser"]().parse_args(
        ["steer", "--host", "local", "--thread", "thread", "--prompt", "Continue", "--no-watch"]
    )
    client = Mock()
    client.request.side_effect = [
        {"serviceTier": "priority"},
        {"thread": {"turns": []}},
        {"turn": {"id": "turn"}},
    ]
    record_tier = Mock(return_value={})
    with patch.dict(
        args.func.__globals__,
        AppServerClient=Mock(return_value=client),
        record_service_tiers=record_tier,
        emit_json=Mock(),
    ):
        args.func(args)

    assert [request.args[0] for request in client.request.call_args_list] == [
        "thread/resume", "thread/read", "turn/start"
    ]
    assert client.request.call_args.args[1] == {
        "threadId": "thread",
        "input": [{"type": "text", "text": "Continue"}],
    }
    record_tier.assert_called_once_with("local", "thread", "priority", "turn", None)
