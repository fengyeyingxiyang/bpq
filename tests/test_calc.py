import json
import shutil
import subprocess
from pathlib import Path

import pytest

JS = Path(__file__).resolve().parent.parent / "app" / "static" / "calc.js"


def run(expr: str):
    out = subprocess.run(["node", "-e", f"const C=require({json.dumps(str(JS))});console.log(JSON.stringify({expr}))"], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="node not installed")


def test_motor_current_and_selection():
    assert run("C.motorCurrent(11,380)") == pytest.approx(21.9, abs=0.3)
    r = run("C.selectDrive(22,'heavy',2000,45)")
    assert r["derate"] == pytest.approx(0.85) and r["need"] == pytest.approx(22 * 1.3 / 0.85)
    assert run("C.selectDrive(22,'fan',0,25)")["need"] == pytest.approx(22)


def test_cable_choice_and_voltage_drop():
    assert run("C.pickCable(22,1,30,380)")["size"] == 4  # 22*1.25=27.5 A -> 4 mm2 (35 A)
    long_run = run("C.pickCable(22,1,300,380)")
    assert long_run["drop"] <= 3 and long_run["size"] > 4 and long_run["bumped"] is True
    assert run("C.pickCable(900,1,10,380)")["size"] is None


def test_brake_resistor():
    r = run("C.brakeResistor(15,100,10,380)")
    assert r["peak"] == pytest.approx(13500) and r["rMax"] == pytest.approx(700 * 700 / 13500)
    assert r["avg"] == pytest.approx(1350)


def test_signal_scaling_both_ways():
    assert run("C.sigToValue(12,'4-20',0,10)") == pytest.approx(5)
    assert run("C.valueToSig(2.5,'4-20',0,10)") == pytest.approx(8)
    assert run("C.sigToValue(5,'0-10',0,100)") == pytest.approx(50)
    assert run("C.valueToSig(60,'1-5',20,100)") == pytest.approx(3)


def test_ziegler_nichols():
    assert run("C.zn(4,10,'pid')") == {"kp": 2.4, "ti": 5, "td": 1.25}
    assert run("C.zn(4,12,'pi')")["ti"] == pytest.approx(10)
