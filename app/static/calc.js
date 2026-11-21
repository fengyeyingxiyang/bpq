/* Pure calculation functions for the tools page (no DOM, so they can be tested with node). Reference values only. */
(function (root) {
  var CABLE = [[1.5, 19], [2.5, 26], [4, 35], [6, 45], [10, 61], [16, 81], [25, 106], [35, 131], [50, 158], [70, 200], [95, 241], [120, 278], [150, 318], [185, 362], [240, 424]];
  var LOAD = { fan: 1.0, const: 1.1, heavy: 1.3 };
  var UDC = { 220: 380, 380: 700, 480: 800, 660: 1100 };

  function motorCurrent(kw, u, eff, pf) {
    return kw * 1000 / (Math.sqrt(3) * u * (eff || 0.9) * (pf || 0.85));
  }
  function derate(altM, tempC) {
    var d = 1;
    if (altM > 1000) d -= Math.min(0.3, (altM - 1000) / 100 * 0.01);
    if (tempC > 40) d -= Math.min(0.2, (tempC - 40) * 0.01);
    return d;
  }
  /* inverter output current needed: motor current x load factor / derating */
  function selectDrive(iMotor, load, altM, tempC) {
    var d = derate(altM || 0, tempC || 40), k = LOAD[load] || 1;
    return { need: iMotor * k / d, factor: k, derate: d };
  }
  function pickCable(iMotor, groupFactor, lengthM, u) {
    var design = iMotor * 1.25 / (groupFactor || 1), row = null;
    for (var i = 0; i < CABLE.length; i++) if (CABLE[i][1] >= design) { row = CABLE[i]; break; }
    if (!row) return { design: design, size: null };
    var s = row[0], drop = Math.sqrt(3) * iMotor * (lengthM || 0) * 0.0225 / s / u * 100;
    // if the voltage drop is over 3 %, go up until it is not (or the table ends)
    var j = CABLE.indexOf(row);
    while (drop > 3 && j < CABLE.length - 1) { j++; s = CABLE[j][0]; drop = Math.sqrt(3) * iMotor * (lengthM || 0) * 0.0225 / s / u * 100; }
    var pe = s <= 16 ? s : s <= 35 ? 16 : s / 2;
    return { design: design, size: s, ampacity: CABLE[j][1], drop: drop, pe: pe, bumped: CABLE[j][0] !== row[0] };
  }
  function brakeResistor(kw, torquePct, dutyPct, volt) {
    var u = UDC[volt] || 700, pb = kw * 1000 * (torquePct / 100) * 0.9;
    return { rMax: u * u / pb, peak: pb, avg: pb * dutyPct / 100, udc: u };
  }
  var RANGES = { '4-20': [4, 20], '0-20': [0, 20], '0-10': [0, 10], '1-5': [1, 5] };
  function sigToValue(sig, type, lo, hi) {
    var r = RANGES[type]; return lo + (sig - r[0]) / (r[1] - r[0]) * (hi - lo);
  }
  function valueToSig(v, type, lo, hi) {
    var r = RANGES[type]; return r[0] + (v - lo) / (hi - lo) * (r[1] - r[0]);
  }
  function zn(ku, pu, mode) {
    if (mode === 'p') return { kp: 0.5 * ku, ti: null, td: null };
    if (mode === 'pi') return { kp: 0.45 * ku, ti: pu / 1.2, td: null };
    return { kp: 0.6 * ku, ti: pu / 2, td: pu / 8 };
  }
  var api = { CABLE: CABLE, motorCurrent: motorCurrent, derate: derate, selectDrive: selectDrive, pickCable: pickCable, brakeResistor: brakeResistor, sigToValue: sigToValue, valueToSig: valueToSig, zn: zn, RANGES: RANGES };
  if (typeof module !== 'undefined' && module.exports) module.exports = api; else root.Calc = api;
})(this);
