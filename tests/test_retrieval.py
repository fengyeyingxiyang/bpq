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


def test_site_search_uses_model_scope_and_relevance_before_source_tie_break(monkeypatch):
    from app import routes_public

    class FakeStore:
        def search(self, codes, text, series, limit, **kwargs):
            assert "ATV320" in text and "施耐德" in text
            assert series == "ATV320" and limit == 15
            return [
                {"title": "ATV320 使用手册", "kind": "manual", "series": "ATV320", "score": 18, "page": 1, "snippet": "OCF"},
                {"title": "ATV320 维修记录", "kind": "case", "series": "ATV320", "score": 30, "page": 2, "snippet": "OCF"},
                {"title": "通用笔记", "kind": "note", "series": "", "score": 50, "page": 1, "snippet": "OCF"},
                {"title": "ATV610 其他系列手册", "kind": "manual", "series": "ATV610", "score": 99, "page": 3, "snippet": "OCF"},
            ]

    class FakeKB:
        def series_list(self):
            return [
                {"id": "ATV320", "title": "施耐德 ATV320", "brand": "施耐德"},
                {"id": "ATV610", "title": "施耐德 ATV610", "brand": "施耐德"},
            ]

    monkeypatch.setattr(routes_public, "store", FakeStore())
    monkeypatch.setattr(routes_public, "kb", FakeKB())
    hits = routes_public._site_search(["OCF"], [], "OCF", "ATV320", 5)
    assert [item["kind"] for item in hits] == ["case", "manual"]
    assert hits[0]["trust_label"].startswith("案例资料")
    assert hits[0]["applicability_label"] == "与所选系列一致"


def test_site_search_ranks_code_candidate_brand_and_series(monkeypatch):
    from app import routes_public

    class FakeStore:
        def search(self, *args, **kwargs):
            return [
                {"title": "西门子 MM440 手册", "kind": "manual", "series": "MM440", "score": 30, "page": 1, "snippet": "F0022"},
                {"title": "ABB ACS880 手册", "kind": "manual", "series": "ACS880", "score": 30, "page": 2, "snippet": "F0022"},
            ]

    class FakeKB:
        def series_list(self):
            return [
                {"id": "MM440", "title": "西门子 MM440", "brand": "西门子"},
                {"id": "ACS880", "title": "ABB ACS880", "brand": "ABB"},
            ]

    monkeypatch.setattr(routes_public, "store", FakeStore())
    monkeypatch.setattr(routes_public, "kb", FakeKB())
    candidates = [
        {"series": "ACS880", "brand": "ABB", "code": "F0022"},
    ]
    hits = routes_public._site_search(["F0022"], candidates, "F0022", None, 5)
    assert hits[0]["series"] == "ACS880"
    assert hits[0]["applicability_label"].startswith("与故障代码候选系列一致")


def test_split_codes_expands_alternate_slash_codes_without_noise():
    from app.store import split_codes

    assert split_codes("A2B3 / 2330") == ["A2B3", "2330"]
    assert split_codes(["OPF1/OPF2", "F0022"]) == ["OPF1", "OPF2", "F0022"]


def test_case_evidence_level_controls_case_search_boost(tmp_path):
    from app.store import LocalStore

    store = LocalStore(tmp_path)
    store.create_doc(
        title="通用故障手册", kind="manual", series="ACS880",
        codes=["2330"], text="2330 接地故障，检查电机电缆对地绝缘。",
    )
    store.create_doc(
        title="第三方转载案例", kind="case", series="ACS880",
        codes=["2330"],
        text="证据等级：C\n来源网站性质：第三方网站托管/转载（非官方来源域名）\n"
             "2330 接地故障，检查电机电缆对地绝缘。",
    )
    hits = store.search(["2330"], "接地故障 电机电缆 对地绝缘", "ACS880")
    assert hits[0]["title"] == "通用故障手册", [(h["title"], h["score"], h["kind"]) for h in hits]

    store.create_doc(
        title="厂家正式案例", kind="case", series="ACS880",
        codes=["2330"],
        text="证据等级：A\n来源网站性质：厂家官方域名（仍需核对文档型号及版本）\n"
             "2330 接地故障，检查电机电缆对地绝缘。",
    )
    hits = store.search(["2330"], "接地故障 电机电缆 对地绝缘", "ACS880")
    assert hits[0]["title"] == "厂家正式案例"


def test_site_search_does_not_let_model_boost_overturn_stronger_evidence(monkeypatch):
    from app import routes_public

    class FakeStore:
        def search(self, *args, **kwargs):
            return [
                {"title": "另一系列的精确故障页", "kind": "manual", "series": "MM440", "score": 60, "page": 1, "snippet": "精确代码和症状"},
                {"title": "候选系列的弱相关页", "kind": "manual", "series": "ACS880", "score": 20, "page": 2, "snippet": "仅提到型号"},
            ]

    class FakeKB:
        def series_list(self):
            return [
                {"id": "MM440", "title": "西门子 MM440", "brand": "西门子"},
                {"id": "ACS880", "title": "ABB ACS880", "brand": "ABB"},
            ]

    monkeypatch.setattr(routes_public, "store", FakeStore())
    monkeypatch.setattr(routes_public, "kb", FakeKB())
    candidates = [{"series": "ACS880", "brand": "ABB", "code": "F0022"}]
    hits = routes_public._site_search(["F0022"], candidates, "F0022 过流", None, 5)
    assert hits[0]["series"] == "MM440"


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
    assert all(item["title"] != "工厂综合物料资料" for item in hits)

    # A generic abbreviation in a materials note is not an exact fault-code hit.
    # The actual fault page remains discoverable because the code is next to its diagnosis.
    code_only = store.search(["OBF"], "OBF", None)
    assert [item["title"] for item in code_only] == ["ATV600 故障诊断手册"]



def test_duplicate_code_entries_use_symptom_to_rank_brand_and_series(monkeypatch):
    from app import routes_public
    from app.kb import Entry

    abb = Entry("ACS880", "OCF", "输出过电流", "加速时负载惯量过大", "延长加速时间", "", "", id="abb", brand="ABB")
    rockwell = Entry("PowerFlex 755", "OCF", "输出过电流", "电机电缆对地短路", "检查电缆绝缘", "", "", id="ab", brand="AB")

    class FakeKB:
        entries = [abb, rockwell]

        def search_text(self, note, series, limit):
            assert "电缆" in note
            return [rockwell, abb]

    monkeypatch.setattr(routes_public, "kb", FakeKB())
    ranked = routes_public._rank_code_entries([abb, rockwell], "启动时报过流，检查电缆", None)
    assert [entry.series for entry in ranked] == ["PowerFlex 755", "ACS880"]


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


def test_kb_search_rewards_literal_chinese_symptom_phrase(tmp_path):
    from app.kb import Entry, KnowledgeBase

    kb = KnowledgeBase(tmp_path)
    generic = Entry("ATV320", "OCF", "过电流", "运行时电流升高", "检查负载", "", "")
    exact = Entry("ATV320", "OLF", "电机过载", "启动时报过流，随后停机", "检查机械卡阻", "", "")
    kb.entries = [generic, exact]
    hits = kb.search_text("启动时报过流")
    assert hits and hits[0] is exact


def test_chinese_symptom_search_still_matches_partial_phrases(store):
    add_manual(store, "PowerFlex 755 故障手册", "PowerFlex 755", {
        1: "启动过程中出现电流过大，检查负载是否卡涩以及加速时间设置。",
        2: "变频器通讯中断时检查网线和控制器连接。",
    })
    hits = store.search([], "启动时报电流过大", "PowerFlex 755")
    assert hits and hits[0]["page"] == 1



def test_symptom_relevance_beats_source_rank_for_duplicate_fault_codes(monkeypatch):
    from app import routes_public
    from app.kb import Entry

    generic_manual = Entry(
        "ACS880", "2330", "接地故障", "一般接地故障说明", "检查输出回路",
        "", "", id="duplicate-id", origin="manual", brand="ABB",
    )
    matching_case = Entry(
        "PowerFlex 755", "2330", "接地故障", "电机电缆对地绝缘异常",
        "隔离后检查电缆绝缘", "", "", id="duplicate-id", origin="case",
        brand="AB", hits=3,
    )

    class FakeKB:
        entries = [generic_manual, matching_case]

        def search_text(self, note, series, limit):
            return [matching_case]

    monkeypatch.setattr(routes_public, "kb", FakeKB())
    ranked = routes_public._rank_code_entries(
        [generic_manual, matching_case], "电机电缆对地绝缘异常", None,
    )
    assert ranked == [matching_case, generic_manual]


def test_source_rank_breaks_ties_when_symptom_relevance_is_equal(monkeypatch):
    from app import routes_public
    from app.kb import Entry

    manual = Entry("ACS880", "2330", "接地故障", "电缆对地短路", "检查绝缘",
                   "", "", id="manual", origin="manual", brand="ABB")
    case = Entry("PowerFlex 755", "2330", "接地故障", "电缆对地短路", "检查绝缘",
                 "", "", id="case", origin="case", brand="AB")

    class FakeKB:
        entries = [manual, case]

        def search_text(self, note, series, limit):
            return []

    monkeypatch.setattr(routes_public, "kb", FakeKB())
    ranked = routes_public._rank_code_entries([case, manual], "无匹配症状", None)
    assert ranked == [manual, case]


def test_extract_codes_handles_dotted_numeric_suffix_and_rejects_truncated_tokens(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "TEST.psv").write_text(
        "# series: TEST\n"
        "E002|基础代码|原因|处理|\n"
        "E002.1|硬件过流|原因|处理|\n"
        "E0021|另一个不同代码|原因|处理|\n"
        "E005.1|母线过压|原因|处理|\n"
        "E.OC1|加速中过电流|原因|处理|\n"
        "F-001|通信故障|原因|处理|\n"
        "F07801|电机过流|原因|处理|\n"
        "880|数字代码|原因|处理|\n"
        "2330|接地故障|原因|处理|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.extract_codes("面板显示 E002.1", "TEST") == (["E002.1"], [])
    assert kb.extract_codes("面板显示 E0021", "TEST") == (["E0021"], [])
    assert [item.code for item in kb.lookup("E002.1", "TEST", strict=True)] == ["E002.1"]
    assert [item.code for item in kb.lookup("E0021", "TEST", strict=True)] == ["E0021"]
    assert kb.extract_codes("报警代码 E005.1", "TEST") == (["E005.1"], [])
    assert kb.extract_codes("故障为 E.OC1 和 F-001", "TEST") == (["E.OC1", "F-001"], [])
    assert kb.extract_codes("故障代码 2330", "TEST") == (["2330"], [])

    # Do not silently shorten a subcode, a longer alphanumeric code, or a model number.
    assert kb.extract_codes("E002.10", "TEST") == ([], [])
    assert kb.extract_codes("E002.1X", "TEST") == ([], [])
    # An unknown subcode must not be fuzzy-corrected to the indexed base code E002.
    assert kb.extract_codes("E002.2", "TEST") == ([], [])
    assert kb.extract_codes("F078010", "TEST") == ([], [])
    assert kb.extract_codes("设备型号 ACS880", "TEST") == ([], [])


def test_site_search_keeps_dotted_subcodes_separate_from_plain_codes(tmp_path):
    store = LocalStore(tmp_path)
    store.create_doc(
        title="MD520 E002.1 案例", kind="case", series="MD520",
        codes=["E002.1"], text="E002.1 硬件过流，检查输出短路。",
    )
    store.create_doc(
        title="其他设备 E0021 案例", kind="case", series="MD520",
        codes=["E0021"], text="E0021 另一种故障代码。",
    )

    hits = store.search(["E002.1"], "", "MD520", limit=10)
    assert [item["title"] for item in hits] == ["MD520 E002.1 案例"]


def test_short_alphabetic_code_remains_exact_when_explicit_in_document_metadata(tmp_path):
    store = LocalStore(tmp_path)
    store.create_doc(
        title="已核实的现场维修案例", kind="case", series="ATV600",
        codes=["OBF"], text="现场已确认故障代码，检查减速阶段和直流母线电压。",
    )

    hits = store.search(["OBF"], "", "ATV600")
    assert hits and hits[0]["title"] == "已核实的现场维修案例"


def test_ambiguous_code_candidates_report_cross_series_brand_candidates():
    from app.routes_public import _ambiguous_code_candidates
    from app.kb import Entry

    abb = Entry("ACS880", "OCF", "输出过电流", "加速中过流", "延长加速时间", "", "", brand="ABB")
    ab = Entry("PowerFlex 755", "OCF", "输出过电流", "电缆对地短路", "检查绝缘", "", "", brand="AB")
    other_code = Entry("ATV320", "OLF", "电机过载", "负载过大", "检查负载", "", "", brand="Schneider")

    result = _ambiguous_code_candidates([abb, ab, other_code], None)
    assert result == [{
        "code": "OCF",
        "candidates": [
            {"brand": "AB", "series": "PowerFlex 755"},
            {"brand": "ABB", "series": "ACS880"},
        ],
    }]
    assert _ambiguous_code_candidates([abb, ab], "ACS880") == []


def test_build_prompt_warns_model_not_to_mix_cross_brand_code_candidates():
    from app.routes_public import _build_prompt

    prompt = _build_prompt(
        ["OCF"], [], [], "", None,
        ambiguous_codes=[{
            "code": "OCF",
            "candidates": [
                {"brand": "ABB", "series": "ACS880"},
                {"brand": "AB", "series": "PowerFlex 755"},
            ],
        }],
    )
    assert "不能混用参数、接线或维修步骤" in prompt
    assert "ACS880" in prompt and "PowerFlex 755" in prompt


def test_ambiguous_code_candidates_distinguish_brands_even_when_series_label_matches():
    from app.routes_public import _ambiguous_code_candidates
    from app.kb import Entry

    abb = Entry("General VFD", "OCF", "输出过电流", "加速中过流", "延长加速时间", "", "", brand="ABB")
    ab = Entry("General VFD", "OCF", "输出过电流", "电缆对地短路", "检查绝缘", "", "", brand="AB")

    result = _ambiguous_code_candidates([abb, ab], None)
    assert len(result) == 1
    assert {item["brand"] for item in result[0]["candidates"]} == {"ABB", "AB"}



def test_store_search_includes_explicit_multi_series_documents_only_for_members(tmp_path):
    store = LocalStore(tmp_path)
    shared = store.create_doc(
        title="ATV600/ATV900 共用接线 FAQ",
        kind="manual",
        series="ATV600/ATV900",
        codes=["OBF"],
        text="OBF 直流母线过压，检查减速阶段和母线电压。",
    )
    other = store.create_doc(
        title="ATV610 专用手册",
        kind="manual",
        series="ATV610",
        codes=["OBF"],
        text="OBF 直流母线过压，检查直流母线电压。",
    )

    assert [item["doc_id"] for item in store.search(["OBF"], "", "ATV600")] == [shared["id"]]
    assert [item["doc_id"] for item in store.search(["OBF"], "", "ATV900")] == [shared["id"]]
    assert [item["doc_id"] for item in store.search(["OBF"], "", "ATV610")] == [other["id"]]
    assert store.search(["OBF"], "", "ATV320") == []


def test_site_search_keeps_multi_series_manual_for_each_canonical_model(monkeypatch, tmp_path):
    from app import routes_public

    store = LocalStore(tmp_path)
    store.create_doc(
        title="ATV630/ATV930 共用 FAQ",
        kind="manual",
        series="ATV630/ATV930",
        codes=["OBF"],
        text="OBF 直流母线过压，核对母线电压和减速设置。",
    )
    store.create_doc(
        title="ATV610 专用资料",
        kind="manual",
        series="ATV610",
        codes=["OBF"],
        text="OBF 直流母线过压，检查直流母线电压。",
    )

    monkeypatch.setattr(routes_public, "store", store)
    # Use the real KB resolver: ATV630 belongs to ATV600 and ATV930 to ATV900.
    hits_600 = routes_public._site_search(["OBF"], [], "OBF", "ATV600", 5)
    hits_900 = routes_public._site_search(["OBF"], [], "OBF", "ATV900", 5)
    hits_610 = routes_public._site_search(["OBF"], [], "OBF", "ATV610", 5)

    assert [item["title"] for item in hits_600] == ["ATV630/ATV930 共用 FAQ"]
    assert [item["title"] for item in hits_900] == ["ATV630/ATV930 共用 FAQ"]
    assert [item["title"] for item in hits_610] == ["ATV610 专用资料"]
    assert hits_600[0]["brand"] == "施耐德"
    assert hits_600[0]["applicability_label"] == "与所选系列一致"
