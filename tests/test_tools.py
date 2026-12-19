import pytest


def test_build_tools_binds_manager(tmp_path, monkeypatch):
    pytest.importorskip("astrbot")
    monkeypatch.chdir(tmp_path)
    from colab_worker.tools import ALL_TOOL_CLASSES, build_tools

    sentinel = object()
    tools = build_tools(sentinel)
    assert len(tools) == len(ALL_TOOL_CLASSES)
    assert all(tool.manager is sentinel for tool in tools)
    names = {tool.name for tool in tools}
    for expected in (
        "colab_status",
        "colab_start",
        "colab_stop",
        "colab_exec",
        "colab_list_tasks",
        "colab_task_logs",
        "colab_kill_task",
        "colab_upload",
        "colab_download",
        "colab_health",
        "colab_restart",
    ):
        assert expected in names
