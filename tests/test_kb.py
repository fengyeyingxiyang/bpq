from pathlib import Path

import pytest

from app.kb import KnowledgeBase, norm

DATA = Path(__file__).resolve().parent.parent / "data"


@pytest.fixture(scope="module")
def kb():
    return KnowledgeBase(DATA)


def test_series_loaded(kb):
    assert {"ATV12", "ATV61", "ATV600"} <= set(kb.series)
    assert all(s["count"] > 0 for s in kb.series.values() if s.get("source") != "现场型号目录 / 公开案例库")


def test_no_malformed_rows():
    for path in DATA.glob("*.psv"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip() and not line.startswith("#"):
                assert len(line.split("|")) == 5, f"{path.name}: {line[:60]}"


def test_field_catalog_models_are_selectable_and_resolvable(kb):
    assert kb.resolve_series("ACS880-01") == "ACS880"
    assert kb.resolve_series("MM440") == "MM440"
    assert kb.resolve_series("MICROMASTER MM440") == "MM440"
    assert kb.resolve_series("G120C") == "G120C"
    assert kb.resolve_series("PowerFlex 755") == "PowerFlex 755"
    assert kb.resolve_series("FC360") == "FC360"

    listed = {item["id"]: item for item in kb.series_list()}
    assert {"ACS880", "MM440", "G120C", "PowerFlex 755", "FC360"} <= set(listed)
    assert listed["MM440"]["case_count"] >= 1
    assert listed["ACS880"]["case_count"] >= 1
    # Catalog-only series do not pretend to have manual fault-code entries.
    assert listed["ACS880"]["count"] == 0


def test_public_case_only_series_are_selectable_and_resolvable(kb):
    listed = {item["id"]: item for item in kb.series_list()}
    expected = {
        "ACS580": ("ABB", 2),
        "FC302": ("丹佛斯", 1),
        "FC360": ("丹佛斯", 1),
    }
    for series, (brand, case_count) in expected.items():
        assert series in listed
        assert listed[series]["brand"] == brand
        assert listed[series]["case_count"] == case_count
        assert listed[series]["count"] == 0
        assert listed[series]["source"] == "现场型号目录 / 公开案例库"
        assert kb.resolve_series(series) == series


def test_lookup_case_insensitive(kb):
    assert kb.lookup("ocf")
    assert kb.lookup(" O-C-F ")
    assert {"ATV12", "ATV61", "ATV600", "ATV320", "ATV340"} <= {e.series for e in kb.lookup("OCF")}


def test_lookup_series_filter(kb):
    hits = kb.lookup("OCF", "ATV600")
    assert [e.series for e in hits] == ["ATV600"]
    # unknown in that series -> falls back to others
    assert kb.lookup("bOF", "ATV600")[0].series != "ATV600"


def test_slash_groups_expanded(kb):
    for c in ("LFF1", "LFF5", "t4CF", "tH5F", "IFd"):
        assert kb.lookup(c, "ATV600"), c


def test_extract_codes_from_chinese_text(kb):
    exact, approx = kb.extract_codes("面板显示 SCF1 短路，怎么办")
    assert exact == ["SCF1"] and not approx
    exact, _ = kb.extract_codes("ocf过流")
    assert exact == ["OCF"]


def test_numeric_codes_in_symptom_text_require_an_explicit_code_label(tmp_path):
    (tmp_path / "x.psv").write_text(
        "# series: X1\n2310|过电流|a|b|\n12|接地故障|a|b|\n", encoding="utf-8"
    )
    kb = KnowledgeBase(tmp_path)
    assert kb.extract_codes("2310")[0] == ["2310"]
    exact, _ = kb.extract_codes("电机运行50Hz，持续12分钟后出现过流", allow_bare_numbers=False)
    assert exact == []
    exact, _ = kb.extract_codes("故障码：2310", allow_bare_numbers=False)
    assert exact == ["2310"]


def test_extract_codes_fuzzy(kb):
    exact, approx = kb.extract_codes("OCFF")
    assert not exact and approx == ["OCF"]


def test_resolve_series(kb):
    assert kb.resolve_series("ATV 630") == "ATV600"
    assert kb.resolve_series("atv12") == "ATV12"
    assert kb.resolve_series("") is None


def test_norm():
    assert norm("COM.E") == "come"


def test_resolve_series_does_not_guess_when_multiple_models_are_present(kb):
    # Nested family aliases are resolved to the most specific model.
    assert kb.resolve_series("ATV610HD15N4") == "ATV610"
    # Two distinct models in one input are ambiguous; the caller must ask/keep unscoped.
    assert kb.resolve_series("ATV610 / ATV900") is None
    assert kb.resolve_series("ATV320 or ATV610") is None


def test_atv900_series_and_codes():
    from app.kb import KnowledgeBase
    kb = KnowledgeBase("data")
    assert kb.resolve_series("ATV930C13N4C") == "ATV900"
    assert kb.resolve_series("ATV630HD15N4") == "ATV600"
    assert kb.lookup("BUF", "ATV900")[0].series == "ATV900"
    assert kb.lookup("INFD", "ATV900")[0].cause
    assert all(e.series != "ATV600" for e in kb.lookup("BUF", "ATV600"))  # falls back to other series


def test_extract_codes_numeric_dotted_dashed(tmp_path):
    from app.kb import KnowledgeBase
    (tmp_path / "x.psv").write_text(
        "# series: X1\n2310|过电流|a|b|\nE.OC1|加速过流|a|b|\nF-001|故障1|a|b|\nF07801|电机过流|a|b|\n", encoding="utf-8")
    kb = KnowledgeBase(tmp_path)
    assert kb.extract_codes("2310")[0] == ["2310"]
    assert kb.extract_codes("E.OC1")[0] == ["E.OC1"]
    assert kb.extract_codes("f-001")[0] == ["F-001"]
    assert kb.extract_codes("F07801 报警")[0] == ["F07801"]
    assert kb.extract_codes("2311")[0] == [] and kb.extract_codes("2311")[1] == []  # no fuzzy match on numbers


def test_search_text_finds_chinese_symptoms_and_common_workshop_synonyms(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OCF|输出过电流|加速时间太短或负载惯量过大|检查机械负载并适当延长加速时间|\n"
        "OHF|变频器过热|散热通道堵塞或环境温度过高|清理风道并检查风扇|\n"
        "USF|欠电压|输入电压偏低或输入缺相|检查电源电压和进线|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.search_text("启动时一加速就过流")[0].code == "OCF"
    assert kb.search_text("电机发烫，温度高")[0].code == "OHF"
    assert kb.search_text("电压偏低")[0].code == "USF"
    assert kb.search_text("completely unrelated words xyz") == []


def test_search_text_respects_series_filter_for_chinese_queries(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "one.psv").write_text(
        "# series: DRIVE_A\nOCF|输出过电流|加速时电流过大|检查负载|\n",
        encoding="utf-8",
    )
    (tmp_path / "two.psv").write_text(
        "# series: DRIVE_B\nOCF|输出过电流|电机短路或接地|检查电缆|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    hits = kb.search_text("输出过流", series="DRIVE_B")
    assert hits and {entry.series for entry in hits} == {"DRIVE_B"}


def test_strict_lookup_never_falls_back_to_another_series(tmp_path):
    (tmp_path / "one.psv").write_text(
        "# series: DRIVE_A\nOCF|输出过电流|加速时电流过大|检查负载|\n",
        encoding="utf-8",
    )
    (tmp_path / "two.psv").write_text(
        "# series: DRIVE_B\nOBF|直流母线过压|减速时间过短|检查制动回路|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.lookup("OBF", "DRIVE_A")  # legacy lookup remains backward compatible
    assert kb.lookup("OBF", "DRIVE_A", strict=True) == []
    assert kb.lookup("OBF", "DRIVE_B", strict=True)[0].series == "DRIVE_B"


def test_extract_codes_respects_selected_series(tmp_path):
    (tmp_path / "one.psv").write_text(
        "# series: DRIVE_A\nOCF|输出过电流|加速时电流过大|检查负载|\n",
        encoding="utf-8",
    )
    (tmp_path / "two.psv").write_text(
        "# series: DRIVE_B\nOBF|直流母线过压|减速时间过短|检查制动回路|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.extract_codes("OBF", "DRIVE_A") == (["OBF"], [])
    assert kb.extract_codes("OBF", "DRIVE_B") == (["OBF"], [])
    assert kb.extract_codes("OCFF", "DRIVE_A") == ([], ["OCF"])


def test_extract_codes_does_not_guess_between_similar_fault_codes(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OCF11|输出过电流一级|负载过大|检查负载|\n"
        "OCF12|输出过电流二级|电机短路|检查电机|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    # Both candidates differ from the input by one character; do not guess.
    assert kb.extract_codes("OCF13") == ([], [])


def test_extract_codes_still_corrects_a_clear_single_typo(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\nOCF|输出过电流|负载过大|检查负载|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.extract_codes("OCFF") == ([], ["OCF"])
    from app.kb import KnowledgeBase
    kb = KnowledgeBase("data")
    assert kb.resolve_series("ATV930C13N4C") == "ATV900"
    assert kb.resolve_series("ATV630HD15N4") == "ATV600"
    assert kb.lookup("BUF", "ATV900")[0].series == "ATV900"
    assert kb.lookup("INFD", "ATV900")[0].cause
    assert all(e.series != "ATV600" for e in kb.lookup("BUF", "ATV600"))  # falls back to other series


def test_extract_codes_numeric_dotted_dashed(tmp_path):
    from app.kb import KnowledgeBase
    (tmp_path / "x.psv").write_text(
        "# series: X1\n2310|过电流|a|b|\nE.OC1|加速过流|a|b|\nF-001|故障1|a|b|\nF07801|电机过流|a|b|\n", encoding="utf-8")
    kb = KnowledgeBase(tmp_path)
    assert kb.extract_codes("2310")[0] == ["2310"]
    assert kb.extract_codes("E.OC1")[0] == ["E.OC1"]
    assert kb.extract_codes("f-001")[0] == ["F-001"]
    assert kb.extract_codes("F07801 报警")[0] == ["F07801"]
    assert kb.extract_codes("2311")[0] == [] and kb.extract_codes("2311")[1] == []  # no fuzzy match on numbers


def test_search_text_finds_chinese_symptoms_and_common_workshop_synonyms(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OCF|输出过电流|加速时间太短或负载惯量过大|检查机械负载并适当延长加速时间|\n"
        "OHF|变频器过热|散热通道堵塞或环境温度过高|清理风道并检查风扇|\n"
        "USF|欠电压|输入电压偏低或输入缺相|检查电源电压和进线|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.search_text("启动时一加速就过流")[0].code == "OCF"
    assert kb.search_text("电机发烫，温度高")[0].code == "OHF"
    assert kb.search_text("电压偏低")[0].code == "USF"
    assert kb.search_text("completely unrelated words xyz") == []


def test_search_text_respects_series_filter_for_chinese_queries(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "one.psv").write_text(
        "# series: DRIVE_A\nOCF|输出过电流|加速时电流过大|检查负载|\n",
        encoding="utf-8",
    )
    (tmp_path / "two.psv").write_text(
        "# series: DRIVE_B\nOCF|输出过电流|电机短路或接地|检查电缆|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    hits = kb.search_text("输出过流", series="DRIVE_B")
    assert hits and {entry.series for entry in hits} == {"DRIVE_B"}


def test_strict_lookup_never_falls_back_to_another_series(tmp_path):
    (tmp_path / "one.psv").write_text(
        "# series: DRIVE_A\nOCF|输出过电流|加速时电流过大|检查负载|\n",
        encoding="utf-8",
    )
    (tmp_path / "two.psv").write_text(
        "# series: DRIVE_B\nOBF|直流母线过压|减速时间过短|检查制动回路|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.lookup("OBF", "DRIVE_A")  # legacy lookup remains backward compatible
    assert kb.lookup("OBF", "DRIVE_A", strict=True) == []
    assert kb.lookup("OBF", "DRIVE_B", strict=True)[0].series == "DRIVE_B"


def test_extract_codes_respects_selected_series(tmp_path):
    (tmp_path / "one.psv").write_text(
        "# series: DRIVE_A\nOCF|输出过电流|加速时电流过大|检查负载|\n",
        encoding="utf-8",
    )
    (tmp_path / "two.psv").write_text(
        "# series: DRIVE_B\nOBF|直流母线过压|减速时间过短|检查制动回路|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.extract_codes("OBF", "DRIVE_A") == (["OBF"], [])
    assert kb.extract_codes("OBF", "DRIVE_B") == (["OBF"], [])
    assert kb.extract_codes("OCFF", "DRIVE_A") == ([], ["OCF"])


def test_extract_codes_does_not_guess_between_similar_fault_codes(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OCF11|输出过电流一级|负载过大|检查负载|\n"
        "OCF12|输出过电流二级|电机短路|检查电机|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    # Both candidates differ from the input by one character; do not guess.
    assert kb.extract_codes("OCF13") == ([], [])


def test_extract_codes_still_corrects_a_clear_single_typo(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\nOCF|输出过电流|负载过大|检查负载|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.extract_codes("OCFF") == ([], ["OCF"])



def test_conflicting_manual_aliases_do_not_depend_on_file_load_order(tmp_path):
    (tmp_path / "one.psv").write_text(
        "# series: DRIVE_A\n# aliases: Shared Family, DRIVE A\n"
        "OCF|输出过电流|负载过大|检查负载|\n",
        encoding="utf-8",
    )
    (tmp_path / "two.psv").write_text(
        "# series: DRIVE_B\n# aliases: Shared Family\n"
        "OCF|输出过电流|电缆短路|检查电缆|\n",
        encoding="utf-8",
    )

    kb = KnowledgeBase(tmp_path)

    assert kb.resolve_series("Shared Family") is None
    assert kb.resolve_series("DRIVE_A") == "DRIVE_A"
    assert kb.resolve_series("DRIVE_B") == "DRIVE_B"
    assert kb.resolve_series("DRIVE A") == "DRIVE_A"


def test_altivar_process_family_alias_stays_ambiguous_but_concrete_models_resolve(kb):
    # ATV600 and ATV900 both advertise the broad "Altivar Process" family name.
    assert kb.resolve_series("Altivar Process") is None
    assert kb.resolve_series("Altivar Process ATV630") == "ATV600"
    assert kb.resolve_series("Altivar Process ATV930") == "ATV900"
    assert kb.resolve_series("ATV630HD15N4") == "ATV600"
    assert kb.resolve_series("ATV930C13N4C") == "ATV900"



def test_search_text_distinguishes_input_and_output_phase_loss(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "IPF|输入缺相|输入侧电源缺相或进线熔断器断开|检查上级电源和输入熔断器|\n"
        "OPF|输出缺相|输出侧缺相或电机电缆断线|检查变频器输出和电机电缆|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    input_hits = kb.search_text("输入端出现缺相后停机", limit=5)
    output_hits = kb.search_text("电机侧出现缺相后停机", limit=5)
    generic_hits = kb.search_text("缺相报警", limit=5)

    assert input_hits and input_hits[0].code == "IPF", [(e.code, e.name) for e in input_hits]
    assert output_hits and output_hits[0].code == "OPF", [(e.code, e.name) for e in output_hits]
    assert {e.code for e in generic_hits} == {"IPF", "OPF"}



def test_search_text_distinguishes_input_and_output_short_circuit(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "ISF|输入短路|输入侧电缆短路或进线绝缘损坏|检查上级进线电缆绝缘|\n"
        "OSF|输出短路|输出侧短路或电机电缆损坏|检查电机及输出电缆|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    input_hits = kb.search_text("进线电缆发生短路后停机", limit=5)
    output_hits = kb.search_text("电机电缆发生短路后停机", limit=5)
    generic_hits = kb.search_text("短路报警", limit=5)

    assert input_hits and input_hits[0].code == "ISF", [(e.code, e.name) for e in input_hits]
    assert output_hits and output_hits[0].code == "OSF", [(e.code, e.name) for e in output_hits]
    assert {e.code for e in generic_hits} == {"ISF", "OSF"}

def test_search_text_distinguishes_input_and_dc_bus_undervoltage(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "USF|输入欠压|输入侧进线电压偏低或上级电源跌落|检查输入三相电压和上级供电回路|\n"
        "F0003|直流母线欠压|直流母线电压过低或母线电压下降|检查整流回路和直流母线测量|\n"
        "BRF|制动回路异常|制动单元故障或制动电阻开路|检查制动单元和制动电阻|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    input_hits = kb.search_text("进线输入欠压后停机", limit=5)
    bus_hits = kb.search_text("直流母线电压偏低后停机", limit=5)
    generic_hits = kb.search_text("欠压报警", limit=5)
    brake_hits = kb.search_text("制动回路异常", limit=5)

    assert input_hits and input_hits[0].code == "USF", [(e.code, e.name) for e in input_hits]
    assert bus_hits and bus_hits[0].code == "F0003", [(e.code, e.name) for e in bus_hits]
    assert {"USF", "F0003"} <= {e.code for e in generic_hits}
    assert "BRF" not in {e.code for e in generic_hits}
    assert brake_hits and brake_hits[0].code == "BRF", [(e.code, e.name) for e in brake_hits]


def test_search_text_generic_undervoltage_keeps_input_and_dc_bus_candidates(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "USF|输入欠电压|输入三相电压低于额定值|检查供电回路|\n"
        "F0003|直流母线欠压|母线电压低于阈值|检查整流回路|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    hits = kb.search_text("欠压报警", limit=5)
    assert {"USF", "F0003"} <= {e.code for e in hits}


def test_search_text_distinguishes_grid_and_regenerative_overvoltage(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OSF|供电电源过压|进线电压过高或上电时电网电压异常|检查输入三相电压和供电线路|\n"
        "OBF|直流母线过电压|减速过快、再生回馈或外部负载反拖导致母线电压升高|核对减速时间和制动单元|\n"
        "BRF|制动回路异常|制动电阻开路或制动单元反馈故障|检查制动回路|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    input_hits = kb.search_text("进线电压过高时过压报警", limit=5)
    regen_hits = kb.search_text("减速再生直流母线过压", limit=5)
    generic_hits = kb.search_text("过压报警", limit=5)
    brake_hits = kb.search_text("制动回路异常", limit=5)

    assert input_hits and input_hits[0].code == "OSF", [(e.code, e.name) for e in input_hits]
    assert regen_hits and regen_hits[0].code == "OBF", [(e.code, e.name) for e in regen_hits]
    assert {"OSF", "OBF"} <= {e.code for e in generic_hits}
    assert "BRF" not in {e.code for e in generic_hits}
    assert brake_hits and brake_hits[0].code == "BRF", [(e.code, e.name) for e in brake_hits]

def test_search_text_distinguishes_motor_drive_process_and_brake_overload(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OLF|电机过载|电机电流持续过大触发电机热保护|核对电机热保护额定电流和机械负载|\n"
        "TLOF|变频器过载|变频器热状态达到过载阈值|检查变频器容量、散热和环境温度|\n"
        "OLC|过程过载|工艺负荷超过过程设定值|检查工艺负荷和过程过载参数|\n"
        "BOF|制动电阻过载|制动电阻热状态超限|检查制动电阻功率和热状态|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    motor_hits = kb.search_text("电机过载报警", limit=5)
    drive_hits = kb.search_text("变频器本体过载报警", limit=5)
    process_hits = kb.search_text("工艺过程负荷过大", limit=5)
    brake_hits = kb.search_text("制动电阻过载", limit=5)
    generic_hits = kb.search_text("过载报警", limit=5)

    assert motor_hits and motor_hits[0].code == "OLF", [(e.code, e.name) for e in motor_hits]
    assert drive_hits and drive_hits[0].code == "TLOF", [(e.code, e.name) for e in drive_hits]
    assert process_hits and process_hits[0].code == "OLC", [(e.code, e.name) for e in process_hits]
    assert brake_hits and brake_hits[0].code == "BOF", [(e.code, e.name) for e in brake_hits]
    assert {"OLF", "TLOF", "OLC", "BOF"} <= {e.code for e in generic_hits}


def test_search_text_does_not_turn_overcurrent_into_overload(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OCF|过电流|输出电流瞬时超过硬件限值|检查电机电缆和负载|\n"
        "OLF|电机过载|电机电流长期过大导致热保护动作|核对电机热保护设置|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    overcurrent_hits = kb.search_text("过流报警", limit=5)
    overload_hits = kb.search_text("电机过载", limit=5)

    assert overcurrent_hits and overcurrent_hits[0].code == "OCF", [(e.code, e.name) for e in overcurrent_hits]
    assert overload_hits and overload_hits[0].code == "OLF", [(e.code, e.name) for e in overload_hits]

def test_search_text_distinguishes_motor_drive_brake_and_cabinet_overheat(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OtF1|PTC电机过热|电机1上的PTC探头检测到过热|检查电机负载、PTC探头和电机通风|\n"
        "tJF|IGBT功率级过热|变频器IGBT结温过高|检查变频器负载、通风和开关频率|\n"
        "BUHF|制动单元过热|制动单元内部温度过高或机柜热开关动作|检查制动单元机柜风扇和通风|\n"
        "BOF|制动电阻过载|制动电阻热状态超限|检查制动电阻功率和热状态|\n"
        "CHF|机柜过热|机柜热开关动作或机柜风扇无反馈|检查机柜风扇、热开关和柜内温度|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    motor_hits = kb.search_text("电机PTC探头过热", limit=5)
    drive_hits = kb.search_text("变频器IGBT温度过高", limit=5)
    brake_unit_hits = kb.search_text("制动单元过热报警", limit=5)
    brake_resistor_hits = kb.search_text("制动电阻过热", limit=5)
    cabinet_hits = kb.search_text("机柜风扇异常导致柜内过热", limit=5)
    generic_hits = kb.search_text("过热报警", limit=5)

    assert motor_hits and motor_hits[0].code == "OtF1", [(e.code, e.name) for e in motor_hits]
    assert drive_hits and drive_hits[0].code == "tJF", [(e.code, e.name) for e in drive_hits]
    assert brake_unit_hits and brake_unit_hits[0].code == "BUHF", [(e.code, e.name) for e in brake_unit_hits]
    assert brake_resistor_hits and brake_resistor_hits[0].code == "BOF", [(e.code, e.name) for e in brake_resistor_hits]
    assert cabinet_hits and cabinet_hits[0].code == "CHF", [(e.code, e.name) for e in cabinet_hits]
    assert {"OtF1", "tJF", "BUHF", "BOF", "CHF"} <= {e.code for e in generic_hits}


def test_search_text_generic_heat_wording_retains_all_thermal_targets(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "OtF1|PTC电机过热|电机PTC探头过热|检查电机探头|\n"
        "tJF|IGBT过热|功率级温度过高|检查散热|\n"
        "BUHF|制动单元过热|制动单元内部温度过高|检查通风|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    hits = kb.search_text("温度过高", limit=5)
    assert {"OtF1", "tJF", "BUHF"} <= {e.code for e in hits}

def test_search_text_distinguishes_network_internal_panel_and_pc_communication(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "CnF|现场总线通信中断|现场总线模块与PLC通信中断|检查网络设置、总线接线和超时|\n"
        "InF3|内部通信异常|变频器内部控制卡之间通信中断|检查内部连接和控制板|\n"
        "SLF3|面板通信中断|与图形显示终端通信中断|检查终端连接和电缆|\n"
        "SLF2|PC通信中断|与调试软件通信中断|检查PC连接电缆和超时|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    network_hits = kb.search_text("PLC现场总线掉线", limit=5)
    internal_hits = kb.search_text("变频器内部卡间通信中断", limit=5)
    panel_hits = kb.search_text("操作面板通信超时", limit=5)
    pc_hits = kb.search_text("调试软件掉线", limit=5)
    generic_hits = kb.search_text("通信中断", limit=5)

    assert network_hits and network_hits[0].code == "CnF", [(e.code, e.name) for e in network_hits]
    assert internal_hits and internal_hits[0].code == "InF3", [(e.code, e.name) for e in internal_hits]
    assert panel_hits and panel_hits[0].code == "SLF3", [(e.code, e.name) for e in panel_hits]
    assert pc_hits and pc_hits[0].code == "SLF2", [(e.code, e.name) for e in pc_hits]
    assert {"CnF", "InF3", "SLF3", "SLF2"} <= {e.code for e in generic_hits}


def test_search_text_generic_disconnect_wording_keeps_multiple_link_layers(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "CnF|现场总线通信中断|PLC现场总线通信中断|检查总线|\n"
        "InF3|内部通信异常|内部控制板通信中断|检查内部连接|\n"
        "SLF3|面板通信中断|图形显示终端断开|检查终端|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    hits = kb.search_text("设备通信掉线", limit=5)
    assert {"CnF", "InF3", "SLF3"} <= {e.code for e in hits}

def test_search_text_distinguishes_safety_external_fault_and_contactor_start_inhibits(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "SAFF|安全功能检测出错误|STOA和STOB安全输入状态不一致|检查STO安全回路和两路输入状态|\n"
        "EPF1|外部故障输入激活|配置为ETF的外部故障输入处于活动状态|排除外部设备故障并检查ETF分配|\n"
        "CrF3|AFE接触器反馈故障|主接触器开启命令发出后未收到接触器反馈|检查主接触器反馈电路和机械状态|\n"
        "FCF1|输出接触器闭合错误|要求输出接触器打开时反馈仍显示闭合|检查输出接触器和反馈接线|\n"
        "CrF1|预充电故障|预充电继电器控制错误或充电电阻损坏|检查预充电回路和供电稳定性|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    safety_hits = kb.search_text("STO安全输入断开后无法启动", limit=5)
    external_hits = kb.search_text("ETF外部故障输入激活无法启动", limit=5)
    main_contactor_hits = kb.search_text("主接触器命令发出后没有反馈启动不了", limit=5)
    output_contactor_hits = kb.search_text("输出接触器保持闭合无法启动", limit=5)
    precharge_hits = kb.search_text("预充电回路异常无法启动", limit=5)
    generic_hits = kb.search_text("普通的变频器启动不了", limit=5)

    assert safety_hits and safety_hits[0].code == "SAFF", [(e.code, e.name) for e in safety_hits]
    assert external_hits and external_hits[0].code == "EPF1", [(e.code, e.name) for e in external_hits]
    assert main_contactor_hits and main_contactor_hits[0].code == "CrF3", [(e.code, e.name) for e in main_contactor_hits]
    assert output_contactor_hits and output_contactor_hits[0].code == "FCF1", [(e.code, e.name) for e in output_contactor_hits]
    assert precharge_hits and precharge_hits[0].code == "CrF1", [(e.code, e.name) for e in precharge_hits]
    assert generic_hits == []


def test_search_text_generic_start_problem_does_not_guess_a_protection_path(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "SAFF|STO安全功能故障|安全输入状态不一致|检查安全回路|\n"
        "EPF1|外部故障输入激活|外部故障输入处于活动状态|检查外部设备|\n"
        "CrF3|主接触器反馈故障|主接触器命令与反馈不一致|检查接触器|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    assert kb.search_text("启动不了") == []

def test_search_text_distinguishes_overspeed_and_encoder_feedback_fault_modes(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "SOF|电机过速|根据速度反馈或估计速度检测到转速超过TFR设定阈值|检查电机参数、负载和TFR/HSP设置|\n"
        "SPF|编码器反馈丢失|编码器断线或无脉冲输入信号|检查编码器、电缆和脉冲输入|\n"
        "EnF|编码器反馈故障|测得速度与估计速度之间的偏差超过允许值|检查编码器配置、信号和电源|\n"
        "AnF|负载不跟随|输出频率与速度反馈之间的偏差不正确|检查电机参数、机械耦合及编码器接线|\n"
        "ECF|编码器连接故障|编码器机械联轴器断裂或连接损坏|检查编码器机械耦合和连接|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    overspeed_hits = kb.search_text("电机转速过高导致超速", limit=5)
    loss_hits = kb.search_text("编码器反馈丢失没有脉冲输入", limit=5)
    mismatch_hits = kb.search_text("测量速度与估算速度不一致", limit=5)
    load_follow_hits = kb.search_text("输出频率与速度反馈不匹配", limit=5)
    coupling_hits = kb.search_text("编码器机械联轴器断裂", limit=5)
    generic_encoder_hits = kb.search_text("编码器故障", limit=5)

    assert overspeed_hits and overspeed_hits[0].code == "SOF", [(e.code, e.name) for e in overspeed_hits]
    assert loss_hits and loss_hits[0].code == "SPF", [(e.code, e.name) for e in loss_hits]
    assert mismatch_hits and mismatch_hits[0].code == "EnF", [(e.code, e.name) for e in mismatch_hits]
    assert load_follow_hits and load_follow_hits[0].code == "AnF", [(e.code, e.name) for e in load_follow_hits]
    assert coupling_hits and coupling_hits[0].code == "ECF", [(e.code, e.name) for e in coupling_hits]
    assert {"SPF", "EnF", "AnF", "ECF"} <= {e.code for e in generic_encoder_hits}


def test_search_text_generic_encoder_problem_keeps_all_encoder_candidates(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "SPF|编码器反馈丢失|编码器没有脉冲输入|检查反馈线路|\n"
        "EnF|编码器反馈故障|测得速度与估计速度偏差超限|检查编码器参数|\n"
        "AnF|负载不跟随|输出频率与速度反馈不匹配|检查机械耦合|\n"
        "ECF|编码器连接故障|编码器机械连接损坏|检查联轴器|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    hits = kb.search_text("encoder fault", limit=5)
    assert {"SPF", "EnF", "AnF", "ECF"} <= {e.code for e in hits}

def test_search_text_distinguishes_analog_live_zero_from_valid_zero_frequency_reference(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "LFF1|AI1 4-20mA信号丢失|模拟量输入AI1电流低于最小阈值，频率给定信号无效|检查AI1回路、PLC模拟量输出和LFL1参数|\n"
        "LFF2|AI2 4-20mA信号丢失|模拟量输入AI2电流低于最小阈值|检查AI2回路和LFL2参数|\n"
        "AI2F|AI2输入故障|AI2输入信号不一致|检查AI2接线和信号值|\n"
        "2|Live Zero错误|4-20mA端子53或54输入低于输入低限值|检查电流回路、输入模式和低限值参数|\n"
        "HSP|最高频率限制|高速频率参数限制了频率给定上限|核对HSP与TFR设置|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    ai2_loss_hits = kb.search_text("AI2的4-20mA频率给定信号断线", limit=5)
    ai1_low_hits = kb.search_text("AI1模拟量电流低于最小阈值", limit=5)
    generic_live_zero_hits = kb.search_text("模拟量给定信号丢失低于阈值", limit=5)
    danfoss_hits = kb.search_text("FC360 Live Zero 4-20mA给定回路低于阈值", limit=5)
    zero_setpoint_hits = kb.search_text("频率给定为0Hz", limit=5)
    frequency_limit_hits = kb.search_text("最高频率限制导致输出频率受限", limit=5)

    assert ai2_loss_hits and ai2_loss_hits[0].code == "LFF2", [(e.code, e.name) for e in ai2_loss_hits]
    assert ai1_low_hits and ai1_low_hits[0].code == "LFF1", [(e.code, e.name) for e in ai1_low_hits]
    assert {"LFF1", "LFF2"} <= {e.code for e in generic_live_zero_hits}
    assert danfoss_hits and danfoss_hits[0].code == "2", [(e.code, e.name) for e in danfoss_hits]
    assert not zero_setpoint_hits or zero_setpoint_hits[0].code not in {"LFF1", "LFF2", "AI2F", "2"}
    assert frequency_limit_hits and frequency_limit_hits[0].code == "HSP"


def test_search_text_normal_analog_loop_does_not_expand_to_live_zero_fault(tmp_path):
    from app.kb import KnowledgeBase

    (tmp_path / "drive.psv").write_text(
        "# series: DRIVE\n"
        "LFF1|AI1 4-20mA信号丢失|模拟量输入AI1电流低于阈值|检查AI1接线|\n"
        "HSP|最高频率限制|高速频率参数限制了输出频率|核对HSP参数|\n",
        encoding="utf-8",
    )
    kb = KnowledgeBase(tmp_path)

    hits = kb.search_text("频率给定为0Hz但4-20mA回路正常", limit=5)
    assert not hits or hits[0].code != "LFF1"

