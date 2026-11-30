import io
import shutil
import tempfile

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter

from app import main
from app.store import LocalStore, clean_text, looks_garbled

H = {"Authorization": "Bearer test-token"}


def blank_pdf(pages=1) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(200, 200)
    b = io.BytesIO()
    w.write(b)
    return b.getvalue()


@pytest.fixture()
def store():
    d = tempfile.mkdtemp(prefix="fa-ret-")
    st = LocalStore(d)
    yield st
    shutil.rmtree(d, ignore_errors=True)


def add_manual(store, title, series, pages, kind="manual"):
    doc = store.create_doc(title, kind, series, "", "")
    store._docs[doc["id"]]["files"].append({"name": "m.pdf", "orig": "m.pdf", "type": "pdf", "size": 1, "pages": len(pages)})
    store._pages[doc["id"]] = [{"page": i, "file": "m.pdf", "text": t} for i, t in pages.items()]
    store._reindex()
    return doc["id"]


PAGES = {
    10: "OCF 过电流\n可能原因：惯量或负载过高；机械堵塞。\n解决措施：减小 [电流限幅] CLI。",
    50: "[进线接触器动作超时] LCT\n设置输入接触器闭合的最长等待时间，默认 5 s。",
    51: "[电流限幅] CLI\n限制变频器输出的最大电流，单位 A。",
    70: "安装环境：温度 -10 ～ 50 ℃，湿度不超过 95 %，无凝露。",
}


def test_clean_text_removes_cjk_gaps():
    assert clean_text("过 电 流 故 障 OCF 已 触发") == "过电流故障 OCF 已触发"
    assert clean_text("Motor thermal current") == "Motor thermal current"


def test_garbled_detection():
    assert looks_garbled("�" * 200)
    assert not looks_garbled("过电流故障，请检查电机和电缆。OCF overcurrent " * 20)
    assert not looks_garbled("短")


def test_code_heading_page_ranks_first(store):
    add_manual(store, "ATV320 编程手册", "ATV320", PAGES)
    r = store.search(["OCF"], "", "ATV320")
    assert r[0]["page"] == 10


def test_parameter_names_from_remedy_find_parameter_pages(store):
    add_manual(store, "ATV320 编程手册", "ATV320", PAGES)
    r = store.search(["LCF"], "输入接触器", "ATV320", params=["进线接触器动作超时", "LCT"])
    assert r and r[0]["page"] == 50
    r = store.search(["OCF"], "", "ATV320", params=["电流限幅", "CLI"])
    assert {x["page"] for x in r} >= {10, 51}


def test_same_series_and_plant_notes_rank_higher(store):
    add_manual(store, "ATV610 编程手册", "ATV610", {5: "OCF 过电流 检查电机"})
    add_manual(store, "ATV320 编程手册", "ATV320", {7: "OCF 过电流 检查电机"})
    r = store.search(["OCF"], "", None)
    assert len(r) == 2
    r = store.search(["OCF"], "", "ATV320")
    assert [x["series"] for x in r] == ["ATV320"]  # other series' manuals are not mixed in
    nid = add_manual(store, "3号机现场案例", "ATV320", {1: "OCF 过电流，原因是皮带跑偏卡住"}, kind="case")
    r = store.search(["OCF"], "", "ATV320")
    assert r[0]["doc_id"] == nid


def test_site_search_adds_source_trust_and_scope_labels(monkeypatch):
    from app import routes_public

    class FakeStore:
        def search(self, *args, **kwargs):
            return [
                {"title": "ATV320 使用手册", "kind": "manual", "kind_label": "手册", "series": "ATV320", "score": 18, "page": 1, "snippet": "OCF"},
                {"title": "ATV320 维修记录", "kind": "case", "kind_label": "现场案例", "series": "ATV320", "score": 30, "page": 2, "snippet": "OCF"},
                {"title": "通用笔记", "kind": "note", "kind_label": "笔记", "series": "", "score": 50, "page": 1, "snippet": "OCF"},
            ]

    monkeypatch.setattr(routes_public, "store", FakeStore())
    hits = routes_public._site_search(["OCF"], [], "OCF", "ATV320", 5)
    assert [item["kind"] for item in hits] == ["manual", "case", "note"]
    assert hits[0]["trust_label"].startswith("手册资料")
    assert hits[0]["applicability_label"] == "与所选系列一致"
    assert hits[-1]["applicability_label"].startswith("通用资料")


def test_selected_series_excludes_documents_without_model_scope(store):
    add_manual(store, "ATV320 编程手册", "ATV320", {1: "OCF 过电流，检查电机"})
    add_manual(store, "未注明型号的维修笔记", "", {1: "OCF 过电流，检查电机"})
    r = store.search(["OCF"], "过电流", "ATV320")
    assert r and all(item["series"] == "ATV320" for item in r)


def test_unselected_search_keeps_unscoped_documents_visible(store):
    add_manual(store, "未注明型号的维修笔记", "", {1: "OCF 过电流，检查电机"})
    r = store.search(["OCF"], "过电流", None)
    assert r and r[0]["series"] == ""


def test_irrelevant_query_returns_nothing(store):
    add_manual(store, "ATV320 编程手册", "ATV320", PAGES)
    assert store.search(["ZZZ9"], "", "ATV320") == []


def test_fault_params_extracted_from_entries():
    ps = main._fault_params([{"cause": "x", "remedy": "检查 [进线接触器动作超时] LCT 超时设置；减小 [电流限幅] CLI。"}])
    assert "进线接触器动作超时" in ps and "LCT" in ps and "CLI" in ps
    bare = main._fault_params([{"cause": "PLC 通信异常", "remedy": "检查 CLI、tUn 与 HRFC；联系 Schneider 代表 and EMC"}])
    assert "CLI" in bare and "tUn" in bare and "HRFC" in bare
    assert "PLC" not in bare and "EMC" not in bare and "and" not in bare


def test_inbox_scan_imports_once_and_detects_series(store):
    store.inbox_dir.mkdir(parents=True, exist_ok=True)
    (store.inbox_dir / "ATV320_编程手册_中文.pdf").write_bytes(blank_pdf())
    (store.inbox_dir / "说明.txt").write_text("ignored", encoding="utf-8")
    resolve = lambda t: "ATV320" if "ATV320" in t.upper() else None  # noqa: E731
    first = store.scan_inbox(resolve, [])
    assert len(first) == 1 and first[0]["ok"] and first[0]["series"] == "ATV320"
    assert store.scan_inbox(resolve, []) == first or store.inbox_status["last"]
    docs = store.list_docs()
    assert len(docs) == 1 and docs[0]["series"] == "ATV320" and docs[0]["kind"] == "manual"


def test_inbox_catalog_name_gives_title(store):
    store.inbox_dir.mkdir(parents=True, exist_ok=True)
    (store.inbox_dir / "1755859.pdf").write_bytes(blank_pdf())
    cat = [{"series": "ATV71", "title": "ATV71 编程手册（中文）1755859", "url": "https://download.se.com/doc/1755859/1755859.pdf"}]
    res = store.scan_inbox(lambda t: None, cat)
    assert res[0]["series"] == "ATV71" and res[0]["title"].startswith("ATV71")


def test_search_test_endpoint():
    with TestClient(main.app) as c:
        r = c.post("/api/admin/search-test", headers=H, data={"code": "OCF", "series": "ATV320"})
        assert r.status_code == 200
        j = r.json()
        assert j["codes"] == ["OCF"] and j["series"] == "ATV320" and "hits" in j and j["params"]
        assert c.post("/api/admin/search-test", data={"code": "OCF"}).status_code == 401


def test_search_test_endpoint_hard_scopes_selected_series(monkeypatch):
    from app import routes_docs

    class FakeKB:
        def resolve_series(self, value):
            return "ATV320" if value == "ATV320" else None

        def extract_codes(self, value, selected_series=None):
            assert selected_series == "ATV320"
            return ["OCF"], []

        def lookup(self, code, selected_series=None, strict=False):
            assert code == "OCF"
            assert selected_series == "ATV320"
            assert strict is True
            return []

    monkeypatch.setattr(routes_docs, "kb", FakeKB())
    monkeypatch.setattr(routes_docs, "_site_search", lambda *args: [])

    with TestClient(main.app) as client:
        response = client.post(
            "/api/admin/search-test",
            headers=H,
            data={"code": "OCF", "series": "ATV320"},
        )
    assert response.status_code == 200
    assert response.json()["entries"] == []


def test_exact_fault_code_heading_outranks_incidental_mention(store):
    add_manual(store, "工厂综合物料资料", "OTHER", {
        1: "通用物料说明：某些记录中出现 OBF 字样，但不涉及变频器故障。",
    })
    add_manual(store, "ATV600 故障诊断手册", "ATV600", {
        12: "OBF 直流总线过压\\n减速时间过短或电源电压过高。",
    })

    hits = store.search(["OBF"], "OBF 直流总线过压", None)
    assert hits and hits[0]["title"] == "ATV600 故障诊断手册"


def test_source_precedence_for_fault_entries():
    from app.routes_public import _entry_source_rank

    assert [_entry_source_rank(x) for x in ("manual", "case", "local", "auto")] == [0, 1, 2, 3]


def test_parameter_reference_pages_survive_strong_exact_code_ranking(store):
    add_manual(store, "ATV320 编程手册", "ATV320", {
        10: "OCF 过电流\\n检查 [电流限幅] CLI。",
        51: "[电流限幅] CLI\\n限制变频器输出的最大电流，单位 A。",
    })
    hits = store.search(["OCF"], "", "ATV320", params=["电流限幅", "CLI"])
    assert hits and hits[0]["page"] == 10
    assert 51 in {item["page"] for item in hits}


def test_chinese_symptom_phrase_order_improves_relevance(store):
    add_manual(store, "ATV600 综合说明书", "ATV600", {
        1: "电机运行温度过高时，应检查散热风道和环境温度。",
        2: "电机启动后立即报过电流故障，检查机械卡阻、电机电缆和加速时间。",
        3: "过电流保护说明：负载变化可能导致输出电流升高。",
    })
    hits = store.search([], "电机启动后立即报过电流故障", "ATV600")
    assert hits and hits[0]["page"] == 2


def test_chinese_symptom_search_still_matches_partial_phrases(store):
    add_manual(store, "PowerFlex 755 故障手册", "PowerFlex 755", {
        1: "启动过程中出现电流过大，检查负载是否卡涩以及加速时间设置。",
        2: "变频器通讯中断时检查网线和控制器连接。",
    })
    hits = store.search([], "启动时报电流过大", "PowerFlex 755")
    assert hits and hits[0]["page"] == 1
