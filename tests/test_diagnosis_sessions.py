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



def test_repair_submission_claim_is_exclusive_and_can_be_released(tmp_path):
    sessions = DiagnosisSessions(tmp_path)
    sid = sessions.create(code="OCF", series="ATV320")
    claimed, token = sessions.claim_repair(sid)
    assert claimed["status"] == "repairing"
    assert token

    try:
        sessions.claim_repair(sid)
    except ValueError as exc:
        assert "正在登记" in str(exc)
    else:
        raise AssertionError("a session must not be claimed twice")

    assert sessions.get(sid)["status"] == "repairing"
    assert sessions.release_repair(sid, "wrong-token") is False
    assert sessions.release_repair(sid, token) is True
    assert sessions.get(sid)["status"] == "active"

    _, token2 = sessions.claim_repair(sid)
    done = sessions.complete(sid, {"case_id": "case-atomic"}, claim_token=token2)
    assert done["status"] == "resolved"
    assert "repair_claim_token" not in done
    assert sessions.get(sid)["repair"]["case_id"] == "case-atomic"


def test_abandoned_repair_claim_expires_and_session_recovers(tmp_path, monkeypatch):
    import app.diagnosis_sessions as session_module

    now = [1000]
    monkeypatch.setattr(session_module.time, "time", lambda: now[0])
    sessions = DiagnosisSessions(tmp_path)
    sid = sessions.create(code="OCF", series="ATV320")
    _, first_token = sessions.claim_repair(sid)
    now[0] += session_module.REPAIR_CLAIM_TTL + 1

    recovered = sessions.get(sid)
    assert recovered["status"] == "active"
    assert "repair_claim_token" not in recovered
    _, second_token = sessions.claim_repair(sid)
    assert first_token != second_token
