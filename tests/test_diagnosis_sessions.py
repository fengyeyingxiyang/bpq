from app.diagnosis_sessions import DiagnosisSessions


def test_sessions_persist_turns_and_repair_completion(tmp_path):
    sessions = DiagnosisSessions(tmp_path)
    sid = sessions.create(code="OCF", series="ATV320", equipment="device-1", initial_note="加速时过流")
    sessions.add_turn(
        sid,
        "加速时过流",
        "先确认空载能否正常启动。",
        codes=["OCF"],
        series="ATV320",
        equipment="device-1",
    )

    # A fresh instance sees the same saved conversation after a program restart.
    reloaded = DiagnosisSessions(tmp_path)
    item = reloaded.get(sid)
    assert item is not None
    assert item["status"] == "active"
    assert item["messages"][0]["role"] == "user"
    assert item["messages"][1]["role"] == "assistant"
    assert item["codes"] == ["OCF"]

    done = reloaded.complete(sid, {"case_id": "case-1", "pending": True})
    assert done["status"] == "resolved"
    assert reloaded.get(sid)["repair"]["case_id"] == "case-1"


def test_sessions_reject_more_turns_after_resolution(tmp_path):
    sessions = DiagnosisSessions(tmp_path)
    sid = sessions.create(initial_note="电机发热")
    sessions.add_turn(sid, "电机发热", "请补充运行电流。")
    sessions.complete(sid, {"case_id": "case-2"})

    try:
        sessions.add_turn(sid, "电流偏高", "进一步分析")
    except ValueError as exc:
        assert "已经完成" in str(exc)
    else:
        raise AssertionError("resolved sessions must be immutable")


def test_session_store_stays_within_configured_capacity(tmp_path, monkeypatch):
    import app.diagnosis_sessions as session_module

    monkeypatch.setattr(session_module, "MAX_SESSIONS", 2)
    sessions = DiagnosisSessions(tmp_path)
    first = sessions.create(initial_note="first")
    second = sessions.create(initial_note="second")
    third = sessions.create(initial_note="third")

    assert sessions.get(first) is None
    assert sessions.get(second) is not None
    assert sessions.get(third) is not None
    assert len(sessions._items) == 2
