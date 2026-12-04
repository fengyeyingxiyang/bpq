"""Server-side access-code gate for the public query workspace.

The access code is stored as a salted PBKDF2 hash in local/site.json. Successful
verification creates a short-lived, HttpOnly cookie signed with a per-configuration
secret; changing the code or toggling the gate invalidates existing sessions.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
from collections import defaultdict, deque
from pathlib import Path

COOKIE_NAME = "bpq_home_access"
COOKIE_TTL = 12 * 60 * 60
HASH_ITERATIONS = 310_000
MIN_CODE_LENGTH = 4
MAX_CODE_LENGTH = 64
_FAILURE_WINDOW = 5 * 60
_MAX_FAILURES = 10

_SITE_LOCK = threading.RLock()
_unlock_failures: dict[str, deque[float]] = defaultdict(deque)


def load_site_data(path: str | Path) -> dict:
    """Read site.json without leaking or interpreting access-control fields."""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def save_site_data(path: str | Path, data: dict) -> None:
    """Atomically persist site settings; keep the file private on POSIX systems."""
    target = Path(path)
    with _SITE_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=target.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            try:
                os.chmod(tmp_name, 0o600)
            except OSError:
                pass
            os.replace(tmp_name, target)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def update_site_data(path: str | Path, update) -> dict:
    """Serialize read-modify-write operations so site title and access settings cannot overwrite each other."""
    with _SITE_LOCK:
        data = load_site_data(path)
        result = update(dict(data))
        next_data = result if isinstance(result, dict) else data
        save_site_data(path, next_data)
        return next_data


def _access_record(path: str | Path) -> dict:
    record = load_site_data(path).get("access", {})
    return record if isinstance(record, dict) else {}


def access_status(path: str | Path) -> dict:
    record = _access_record(path)
    has_code = bool(record.get("salt") and record.get("hash") and record.get("secret"))
    return {"enabled": bool(record.get("enabled")) and has_code, "has_code": has_code}


def configure_access(path: str | Path, enabled: bool, access_code: str | None = None) -> dict:
    """Set the access gate. An empty code means keep the current code unchanged."""
    code = (access_code or "").strip()
    if code and not MIN_CODE_LENGTH <= len(code) <= MAX_CODE_LENGTH:
        raise ValueError(f"访问码长度应为 {MIN_CODE_LENGTH}～{MAX_CODE_LENGTH} 个字符")

    changed_code = bool(code)

    def update(data: dict) -> dict:
        old = data.get("access", {})
        access = dict(old) if isinstance(old, dict) else {}
        if code:
            salt = secrets.token_bytes(16)
            digest = hashlib.pbkdf2_hmac("sha256", code.encode("utf-8"), salt, HASH_ITERATIONS, dklen=32)
            access.update({
                "salt": base64.b64encode(salt).decode("ascii"),
                "hash": digest.hex(),
                "iterations": HASH_ITERATIONS,
            })
        has_code = bool(access.get("salt") and access.get("hash"))
        if enabled and not has_code:
            raise ValueError("请先设置访问码，再开启首页访问限制")
        if changed_code or bool(access.get("enabled")) != bool(enabled) or not access.get("secret"):
            # Rotating this secret invalidates cookies already issued to browsers.
            access["secret"] = secrets.token_urlsafe(32)
        access["enabled"] = bool(enabled)
        data["access"] = access
        return data

    update_site_data(path, update)
    return access_status(path)


def verify_access_code(path: str | Path, supplied: str) -> bool:
    record = _access_record(path)
    if not access_status(path)["enabled"]:
        return False
    try:
        salt = base64.b64decode(record["salt"], validate=True)
        iterations = int(record.get("iterations", HASH_ITERATIONS))
        expected = str(record["hash"])
        if len(expected) != 64 or iterations < 100_000 or iterations > 1_000_000:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", supplied.strip().encode("utf-8"), salt, iterations, dklen=32).hex()
    except (KeyError, TypeError, ValueError):
        return False
    return hmac.compare_digest(actual, expected)


def issue_access_cookie(path: str | Path) -> str:
    record = _access_record(path)
    expires = int(time.time()) + COOKIE_TTL
    payload = f"{expires}:{record.get('hash', '')}".encode("utf-8")
    signature = hmac.new(str(record["secret"]).encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return f"{expires}.{signature}"


def valid_access_cookie(path: str | Path, token: str | None) -> bool:
    if not token or not access_status(path)["enabled"]:
        return False
    try:
        exp_text, signature = token.split(".", 1)
        expires = int(exp_text)
        if expires <= int(time.time()) or expires > int(time.time()) + COOKIE_TTL + 60:
            return False
        record = _access_record(path)
        payload = f"{expires}:{record['hash']}".encode("utf-8")
        expected = hmac.new(str(record["secret"]).encode("utf-8"), payload, hashlib.sha256).hexdigest()
    except (KeyError, TypeError, ValueError):
        return False
    return hmac.compare_digest(signature, expected)


def unlock_rate_limited(ip: str) -> bool:
    now = time.monotonic()
    queue = _unlock_failures[ip]
    while queue and now - queue[0] > _FAILURE_WINDOW:
        queue.popleft()
    if len(_unlock_failures) > 2000:
        for key in [key for key, values in _unlock_failures.items() if not values or now - values[-1] > _FAILURE_WINDOW]:
            _unlock_failures.pop(key, None)
    return len(queue) >= _MAX_FAILURES


def record_unlock_failure(ip: str) -> None:
    _unlock_failures[ip].append(time.monotonic())


def clear_unlock_failures(ip: str) -> None:
    _unlock_failures.pop(ip, None)


LOGIN_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#155eef">
<title>访问验证</title>
<style>
*{box-sizing:border-box}body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:22px;background:linear-gradient(145deg,#edf3fb,#f7f9fc 58%,#e9f0fb);color:#1d2d45;font:16px/1.55 -apple-system,BlinkMacSystemFont,"Microsoft YaHei",sans-serif}
.panel{width:100%;max-width:390px;padding:30px 26px 26px;border:1px solid #e0e8f2;border-radius:20px;background:#fff;box-shadow:0 16px 48px rgba(28,55,90,.1)}
.mark{width:48px;height:48px;display:flex;align-items:center;justify-content:center;border-radius:15px;background:#155eef;color:#fff;font-size:25px;font-weight:800}
h1{margin:18px 0 4px;font-size:22px}p{margin:0;color:#718096;font-size:14px}
label{display:block;margin:22px 0 6px;font-size:13px;font-weight:650;color:#52657e}
input{width:100%;height:48px;padding:0 13px;border:1px solid #d5dfeb;border-radius:11px;font:inherit;outline:none}
input:focus{border-color:#155eef;box-shadow:0 0 0 3px rgba(21,94,239,.12)}
button{width:100%;height:48px;margin-top:14px;border:0;border-radius:11px;background:#155eef;color:#fff;font:inherit;font-weight:700;cursor:pointer}
button:disabled{opacity:.6;cursor:wait}
#message{min-height:22px;margin-top:10px;color:#b42318;font-size:13px}
@media(prefers-color-scheme:dark){body{background:#0f1723;color:#edf3fb}.panel{background:#182331;border-color:#304158}.mark{background:#4a92f5}p{color:#a0afc2}label{color:#bfccdc}input{background:#101a27;border-color:#3a4a60;color:#edf3fb}button{background:#4a92f5;color:#071322}}
</style>
</head>
<body>
<main class="panel">
  <div class="mark" aria-hidden="true">电</div>
  <h1>请输入访问码</h1>
  <p>本站已启用访问限制，验证通过后即可进入。</p>
  <form id="unlockForm">
    <label for="accessCode">访问码</label>
    <input id="accessCode" type="password" autocomplete="current-password" required autofocus>
    <button id="submitButton" type="submit">验证并进入</button>
    <div id="message" role="alert" aria-live="polite"></div>
  </form>
</main>
<script>
(function(){
  var form=document.getElementById('unlockForm');
  var input=document.getElementById('accessCode');
  var button=document.getElementById('submitButton');
  var message=document.getElementById('message');
  form.addEventListener('submit',function(ev){
    ev.preventDefault();
    var code=input.value;
    if(!code){input.focus();return;}
    button.disabled=true;button.textContent='正在验证…';message.textContent='';
    fetch('/api/access/unlock',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:code}),credentials:'same-origin'})
      .then(function(r){return r.json().catch(function(){return {};}).then(function(j){if(!r.ok)throw new Error(j.detail||'访问码验证失败');return j;});})
      .then(function(){location.reload();})
      .catch(function(e){message.textContent=e.message||'访问码验证失败';input.select();})
      .then(function(){button.disabled=false;button.textContent='验证并进入';});
  });
})();
</script>
</body>
</html>
"""
