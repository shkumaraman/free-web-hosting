import ast
import asyncio
import copy
import hashlib
import heapq
import json
import mimetypes
import os
import random
import re
import time
import types
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import (
    Body,
    FastAPI,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from simpleeval import EvalWithCompoundTypes, FeatureNotAvailable

try:
    import orjson
except Exception:
    orjson = None

try:
    import jwt as pyjwt
except Exception:
    pyjwt = None

_hf_fs = None

HF_TOKEN = os.getenv("HF_TOKEN")
BUCKET_NAME = os.getenv("BUCKET_NAME", "plygram/backend")
CLOUD_SYNC_LOCK = asyncio.Lock()
MAX_UPLOAD_SIZE = 50 * 1024 * 1024

AUTH_SECRET = os.getenv("AUTH_SECRET")
AUTH_ALGORITHM = os.getenv("AUTH_ALGORITHM", "HS256")
AUTH_EMULATOR = os.getenv("AUTH_EMULATOR", "false").lower() in ("1", "true", "yes")

LOCAL_FLUSH_INTERVAL = int(os.getenv("LOCAL_FLUSH_INTERVAL", "20"))
CLOUD_SYNC_INTERVAL = int(os.getenv("CLOUD_SYNC_INTERVAL", "300"))
EPHEMERAL_ROOTS: Set[str] = {
    p.strip().strip("/")
    for p in os.getenv("EPHEMERAL_ROOTS", "").split(",")
    if p.strip().strip("/")
}
WS_QUEUE_MAX = int(os.getenv("WS_QUEUE_MAX", "300"))
MAX_INDEX_CACHE = int(os.getenv("MAX_INDEX_CACHE", "200"))

DATABASE: Dict[str, Any] = {}
RULES: Dict[str, Any] = {}
INDEX_CACHE: Dict[str, Dict[str, List[tuple]]] = {}
db_lock = asyncio.Lock()


class _SubNode:
    __slots__ = ("subs", "children")

    def __init__(self):
        self.subs: Dict[WebSocket, Optional[Dict[str, Any]]] = {}
        self.children: Dict[str, "_SubNode"] = {}


SUB_ROOT = _SubNode()
ws_subs: Dict[WebSocket, Set[str]] = {}
active_websockets: Set[WebSocket] = set()
ws_disconnect_ops: Dict[WebSocket, Dict[str, tuple]] = {}
ws_queues: Dict[WebSocket, asyncio.Queue] = {}
broadcast_queue: Optional[asyncio.Queue] = None

DB_DIRTY = False
CLOUD_DIRTY = False
PULL_OK = False

STORAGE_DIR = os.getenv("STORAGE_DIR", "./data")
RULES_FILE = os.path.join(STORAGE_DIR, "rules.json")
DB_FILE = os.path.join(STORAGE_DIR, "db.json")
BACKUPS_DIR = os.path.join(STORAGE_DIR, "backups")
UPLOADS_DIR = os.path.join(STORAGE_DIR, "uploads")

os.makedirs(BACKUPS_DIR, exist_ok=True)
os.makedirs(UPLOADS_DIR, exist_ok=True)

try:
    os.chmod(STORAGE_DIR, 0o777)
    os.chmod(UPLOADS_DIR, 0o777)
    os.chmod(BACKUPS_DIR, 0o777)
except Exception:
    pass

PUSH_CHARS = "-0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz"
ATTACHMENT_EXTS = {".html", ".htm", ".svg", ".xml", ".xhtml", ".js", ".mjs", ".swf"}
NO_STORE_HEADERS = {"Cache-Control": "no-store, max-age=0"}


def _clean_str(val: str) -> str:
    try:
        val.encode("utf-8")
        return val
    except UnicodeEncodeError:
        return val.encode("utf-8", "replace").decode("utf-8")


def dumps_bytes(obj: Any) -> bytes:
    if orjson is not None:
        try:
            return orjson.dumps(obj)
        except (TypeError, ValueError):
            pass
    try:
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "replace")
    except Exception:
        return json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode("utf-8")


def dumps_str(obj: Any, indent: Optional[int] = None) -> str:
    if indent is None and orjson is not None:
        try:
            return orjson.dumps(obj).decode("utf-8", "replace")
        except (TypeError, ValueError):
            pass
    try:
        if indent is None:
            return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
        return json.dumps(obj, indent=indent, ensure_ascii=False)
    except Exception:
        if indent is None:
            return json.dumps(obj, separators=(",", ":"), ensure_ascii=True)
        return json.dumps(obj, indent=indent, ensure_ascii=True)


def fast_clone(val: Any) -> Any:
    if val is None or isinstance(val, (str, int, float, bool)):
        return val
    if orjson is not None:
        try:
            return orjson.loads(orjson.dumps(val))
        except Exception:
            pass
    return copy.deepcopy(val)


def _values_equal(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, dict) and isinstance(b, dict):
        if len(a) != len(b):
            return False
        for k, va in a.items():
            if k not in b or not _values_equal(va, b[k]):
                return False
        return True
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return False
        return all(_values_equal(x, y) for x, y in zip(a, b))
    return a == b


def jresp(obj: Any, status_code: int = 200, headers: Optional[Dict[str, str]] = None) -> Response:
    return Response(
        content=dumps_bytes(obj),
        status_code=status_code,
        media_type="application/json",
        headers=headers,
    )


def has_any_subscribers() -> bool:
    return bool(SUB_ROOT.subs or SUB_ROOT.children)


def sub_add(path: str, ws: WebSocket, q_spec: Optional[Dict[str, Any]]):
    parts = [p for p in path.split("/") if p] if path else []
    node = SUB_ROOT
    for p in parts:
        nxt = node.children.get(p)
        if nxt is None:
            nxt = _SubNode()
            node.children[p] = nxt
        node = nxt
    node.subs[ws] = q_spec
    ws_subs.setdefault(ws, set()).add(path)


def sub_remove(path: str, ws: WebSocket):
    parts = [p for p in path.split("/") if p] if path else []
    stack: List[Tuple[_SubNode, str, _SubNode]] = []
    node = SUB_ROOT
    for p in parts:
        nxt = node.children.get(p)
        if nxt is None:
            break
        stack.append((node, p, nxt))
        node = nxt
    else:
        node.subs.pop(ws, None)
        while stack:
            parent, key, child = stack.pop()
            if not child.subs and not child.children:
                parent.children.pop(key, None)
            else:
                break
    paths = ws_subs.get(ws)
    if paths is not None:
        paths.discard(path)
        if not paths:
            ws_subs.pop(ws, None)


def sub_remove_ws(ws: WebSocket):
    paths = ws_subs.pop(ws, None)
    if paths:
        for p in paths:
            parts = [seg for seg in p.split("/") if seg] if p else []
            stack: List[Tuple[_SubNode, str, _SubNode]] = []
            node = SUB_ROOT
            for seg in parts:
                nxt = node.children.get(seg)
                if nxt is None:
                    break
                stack.append((node, seg, nxt))
                node = nxt
            else:
                node.subs.pop(ws, None)
                while stack:
                    parent, key, child = stack.pop()
                    if not child.subs and not child.children:
                        parent.children.pop(key, None)
                    else:
                        break


class AuthContext:
    def __init__(self, claims: Dict[str, Any]):
        claims = dict(claims or {})
        safe_claims = {k: v for k, v in claims.items() if isinstance(k, str) and k.isidentifier()}
        self.__dict__.update(safe_claims)
        if "uid" not in safe_claims:
            self.uid = claims.get("uid") or claims.get("sub") or claims.get("user_id")
        self.token = types.SimpleNamespace(**safe_claims)

    def __repr__(self):
        return f"AuthContext(uid={getattr(self, 'uid', None)!r})"


def _extract_raw_token(headers, query_params) -> Optional[str]:
    auth_header = headers.get("authorization") or headers.get("Authorization")
    if auth_header and auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    q_token = query_params.get("auth") or query_params.get("access_token")
    if q_token:
        return q_token
    return None


def _resolve_auth_from_token(raw_token: Optional[str]) -> Optional[AuthContext]:
    if not raw_token:
        return None
    if AUTH_SECRET and pyjwt is not None:
        try:
            claims = pyjwt.decode(raw_token, AUTH_SECRET, algorithms=[AUTH_ALGORITHM])
            return AuthContext(claims)
        except Exception:
            return None
    if AUTH_EMULATOR:
        try:
            claims = json.loads(raw_token)
            if isinstance(claims, dict):
                return AuthContext(claims)
        except Exception:
            return None
    return None


def resolve_auth(request: Request) -> Optional[AuthContext]:
    raw_token = _extract_raw_token(request.headers, request.query_params)
    return _resolve_auth_from_token(raw_token)


def resolve_auth_ws(websocket: WebSocket) -> Optional[AuthContext]:
    raw_token = _extract_raw_token(websocket.headers, websocket.query_params)
    return _resolve_auth_from_token(raw_token)


def generate_etag(data: Any) -> str:
    if data is None:
        return '"null"'
    raw = None
    if orjson is not None:
        try:
            raw = orjson.dumps(data, option=orjson.OPT_SORT_KEYS)
        except (TypeError, ValueError):
            raw = None
    if raw is None:
        try:
            raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "replace")
        except Exception:
            raw = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return '"' + hashlib.md5(raw).hexdigest() + '"'


def wants_etag(request: Request) -> bool:
    h = request.headers
    return bool(h.get("if-match") or h.get("if-none-match") or h.get("x-firebase-etag"))


def get_hf_fs():
    global _hf_fs
    if not HF_TOKEN or HF_TOKEN.startswith("hf_YOUR"):
        return None
    if _hf_fs is not None:
        return _hf_fs
    try:
        from huggingface_hub import HfFileSystem
        _hf_fs = HfFileSystem(token=HF_TOKEN)
        return _hf_fs
    except Exception:
        return None


def _push_single_file_sync(local_path: str, remote_rel_path: str) -> bool:
    fs = get_hf_fs()
    if not fs:
        return False
    target_path = f"hf://buckets/{BUCKET_NAME}/{remote_rel_path.lstrip('/')}"
    try:
        fs.put_file(local_path, target_path)
        return True
    except Exception:
        return False


async def push_single_file_to_hf(local_path: str, remote_rel_path: str) -> bool:
    return await asyncio.to_thread(_push_single_file_sync, local_path, remote_rel_path)


def _delete_sync(remote_rel_path: str) -> bool:
    fs = get_hf_fs()
    if not fs:
        return False
    target_path = f"hf://buckets/{BUCKET_NAME}/{remote_rel_path.lstrip('/')}"
    try:
        if fs.exists(target_path):
            fs.rm(target_path)
        return True
    except Exception:
        return False


async def run_cloud_delete(relative_path: str):
    await asyncio.to_thread(_delete_sync, relative_path)


def _cleanup_files_bg(local_files: List[str], cloud_paths: List[str]):
    if not local_files and not cloud_paths:
        return

    async def _run():
        for lf in set(local_files):
            try:
                if os.path.isfile(lf):
                    os.remove(lf)
            except Exception:
                pass
        for cp in set(cloud_paths):
            await run_cloud_delete(cp)

    asyncio.create_task(_run())


async def run_state_sync(direction: str, files_to_push: Optional[List[str]] = None) -> bool:
    global PULL_OK
    if not HF_TOKEN or HF_TOKEN.startswith("hf_YOUR"):
        PULL_OK = True
        return True

    def _sync() -> bool:
        global PULL_OK
        fs = get_hf_fs()
        if not fs:
            PULL_OK = True
            return direction != "push"
        base_remote = f"hf://buckets/{BUCKET_NAME}"
        state_files = files_to_push or ["db.json", "rules.json"]

        if direction == "pull":
            pull_succeeded = False
            for _ in range(3):
                try:
                    for sf in ["db.json", "rules.json"]:
                        rf = f"{base_remote}/{sf}"
                        lf = os.path.join(STORAGE_DIR, sf)
                        if fs.exists(rf):
                            fs.get_file(rf, lf)

                    remote_backups = f"{base_remote}/backups"
                    if fs.exists(remote_backups):
                        backup_files = fs.ls(remote_backups, detail=False)
                        for rbf in backup_files:
                            fname = os.path.basename(rbf)
                            local_bf = os.path.join(BACKUPS_DIR, fname)
                            if fname.endswith(".json") and not os.path.exists(local_bf):
                                fs.get_file(rbf, local_bf)
                    pull_succeeded = True
                    break
                except Exception:
                    time.sleep(1)

            if pull_succeeded or os.path.exists(DB_FILE):
                PULL_OK = True
            return pull_succeeded

        elif direction == "push":
            if not PULL_OK:
                return False
            all_ok = True
            for sf in state_files:
                lf = os.path.join(STORAGE_DIR, sf)
                rf = f"{base_remote}/{sf}"
                if os.path.isfile(lf):
                    try:
                        fs.put_file(lf, rf)
                    except Exception:
                        all_ok = False
            return all_ok
        return True

    try:
        async with CLOUD_SYNC_LOCK:
            return await asyncio.to_thread(_sync)
    except Exception:
        return False


def strip_json_suffix(path: str) -> str:
    if path.endswith(".json"):
        return path[:-5]
    return path


def _atomic_write_bytes(path: str, data: bytes):
    tmp_path = f"{path}.tmp-{os.getpid()}-{random.randint(0, 999999)}"
    try:
        with open(tmp_path, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
        raise


def _atomic_write_text(path: str, text: str):
    _atomic_write_bytes(path, text.encode("utf-8", "replace"))


def _safe_backup_path(filename: str) -> str:
    clean_name = os.path.basename(filename)
    backups_abs = os.path.abspath(BACKUPS_DIR)
    full_path = os.path.abspath(os.path.join(backups_abs, clean_name))
    if not full_path.startswith(backups_abs + os.sep):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename")
    return full_path


def server_now_ms() -> int:
    return int(time.time() * 1000)


def generate_push_id() -> str:
    now_ms = server_now_ms()
    time_chars = [""] * 8
    for i in range(7, -1, -1):
        time_chars[i] = PUSH_CHARS[now_ms % 64]
        now_ms //= 64
    rand_chars = "".join(random.choices(PUSH_CHARS, k=12))
    return "".join(time_chars) + rand_chars


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def is_server_value(val: Any) -> bool:
    return isinstance(val, dict) and len(val) == 1 and ".sv" in val


def _is_ephemeral_path(path_parts: List[str]) -> bool:
    return bool(EPHEMERAL_ROOTS and path_parts and path_parts[0] in EPHEMERAL_ROOTS)


def _persistent_view(data: Dict[str, Any]) -> Dict[str, Any]:
    if not EPHEMERAL_ROOTS:
        return data
    return {k: v for k, v in data.items() if k not in EPHEMERAL_ROOTS}


def resolve_server_values(val: Any, existing: Any = None, now_ms: Optional[int] = None) -> Any:
    if now_ms is None:
        now_ms = server_now_ms()
    if is_server_value(val):
        spec = val[".sv"]
        if spec == "timestamp":
            return now_ms
        if isinstance(spec, dict) and "increment" in spec:
            delta = spec["increment"]
            if _is_number(delta):
                base = existing if _is_number(existing) else 0
                return base + delta
        return None
    if isinstance(val, dict):
        resolved = {}
        for k, v in val.items():
            clean_k = _clean_str(str(k)) if isinstance(k, str) else str(k)
            child_existing = existing.get(clean_k) if isinstance(existing, dict) else None
            resolved[clean_k] = resolve_server_values(v, child_existing, now_ms)
        return resolved
    if isinstance(val, list):
        items = []
        for i, v in enumerate(val):
            child_existing = existing.get(str(i)) if isinstance(existing, dict) else None
            items.append(resolve_server_values(v, child_existing, now_ms))
        return items
    return val


def normalize_firebase_data(val: Any) -> Any:
    if val is None:
        return None
    if isinstance(val, str):
        return _clean_str(val)
    if isinstance(val, list):
        val = {str(i): v for i, v in enumerate(val)}
    if isinstance(val, dict):
        cleaned = {}
        for k, v in val.items():
            clean_k = _clean_str(str(k)) if isinstance(k, str) else str(k)
            nv = normalize_firebase_data(v)
            if nv is not None:
                cleaned[clean_k] = nv
        return cleaned if cleaned else None
    return val


def get_nested(data: dict, path_parts: List[str]) -> Any:
    current = data
    for part in path_parts:
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _with_set(node: Any, parts: List[str], val: Any) -> Any:
    if not parts:
        return val
    new_node = dict(node) if isinstance(node, dict) else {}
    head = parts[0]
    sub = _with_set(new_node.get(head), parts[1:], val)
    if sub is None:
        new_node.pop(head, None)
    else:
        new_node[head] = sub
    return new_node if new_node else None


class RuleDataSnapshot:
    def __init__(self, value: Any, root_val: Any = None, path: Optional[List[str]] = None):
        self._value = value
        self._root = root_val if root_val is not None else value
        self._path = path or []

    def val(self) -> Any:
        return self._value

    def exists(self) -> bool:
        return self._value is not None

    def child(self, path: str) -> "RuleDataSnapshot":
        parts = [p for p in str(path).strip("/").split("/") if p]
        new_path = self._path + parts
        if not isinstance(self._value, dict):
            return RuleDataSnapshot(None, self._root, new_path)
        curr = self._value
        for p in parts:
            if isinstance(curr, dict) and p in curr:
                curr = curr[p]
            else:
                return RuleDataSnapshot(None, self._root, new_path)
        return RuleDataSnapshot(curr, self._root, new_path)

    def parent(self) -> "RuleDataSnapshot":
        if not self._path:
            return self
        parent_path = self._path[:-1]
        parent_val = get_nested(self._root, parent_path) if isinstance(self._root, dict) else None
        return RuleDataSnapshot(parent_val, self._root, parent_path)

    def hasChild(self, path: str) -> bool:
        return self.child(path).exists()

    def hasChildren(self, keys: Any = None) -> bool:
        if not isinstance(self._value, dict):
            return False
        if keys is None:
            return len(self._value) > 0
        if isinstance(keys, (list, tuple)):
            return all(str(k) in self._value for k in keys)
        return False

    def isString(self) -> bool:
        return isinstance(self._value, str)

    def isNumber(self) -> bool:
        return isinstance(self._value, (int, float)) and not isinstance(self._value, bool)

    def isBoolean(self) -> bool:
        return isinstance(self._value, bool)

    def contains(self, sub: Any) -> bool:
        if isinstance(self._value, (str, list, dict)):
            return str(sub) in self._value
        return False

    def beginsWith(self, prefix: Any) -> bool:
        return isinstance(self._value, str) and self._value.startswith(str(prefix))

    def endsWith(self, suffix: Any) -> bool:
        return isinstance(self._value, str) and self._value.endswith(str(suffix))

    def replace(self, old: Any, new: Any) -> str:
        if not isinstance(self._value, str):
            return ""
        return self._value.replace(str(old), str(new))

    def toLowerCase(self) -> str:
        return self._value.lower() if isinstance(self._value, str) else ""

    def toUpperCase(self) -> str:
        return self._value.upper() if isinstance(self._value, str) else ""

    def matches(self, pattern: Any) -> bool:
        if not isinstance(self._value, str) or len(self._value) > 2000:
            return False
        try:
            pat_str = str(pattern)
            flags = 0
            if pat_str.startswith("/") and pat_str.rfind("/") > 0:
                last_slash = pat_str.rfind("/")
                flag_str = pat_str[last_slash + 1 :]
                pat_str = pat_str[1:last_slash]
                if "i" in flag_str:
                    flags |= re.IGNORECASE
                if "m" in flag_str:
                    flags |= re.MULTILINE
                if "s" in flag_str:
                    flags |= re.DOTALL
            return bool(re.search(pat_str, self._value, flags))
        except Exception:
            return False

    def length(self) -> int:
        if isinstance(self._value, (str, list, dict)):
            return len(self._value)
        return 0


class SafeRuleEval(EvalWithCompoundTypes):
    ALLOWED_METHODS = {
        "val",
        "child",
        "parent",
        "exists",
        "hasChild",
        "hasChildren",
        "isString",
        "isNumber",
        "isBoolean",
        "contains",
        "beginsWith",
        "endsWith",
        "replace",
        "toLowerCase",
        "toUpperCase",
        "matches",
        "length",
    }

    def _eval_attribute(self, node):
        obj = self._eval(node.value)
        if node.attr == "length":
            if isinstance(obj, RuleDataSnapshot):
                return obj.length()
            if isinstance(obj, (str, list, dict)):
                return len(obj)
            return 0
        return super()._eval_attribute(node)

    def _eval_call(self, node):
        if isinstance(node.func, ast.Attribute):
            attr = node.func.attr
            if attr in self.ALLOWED_METHODS:
                obj = self._eval(node.func.value)
                if not isinstance(obj, RuleDataSnapshot):
                    obj = RuleDataSnapshot(obj)
                method = getattr(obj, attr)
                args = [self._eval(a) for a in node.args]
                return method(*args)
            raise FeatureNotAvailable(f"Method '{attr}' is not permitted")
        return super()._eval_call(node)


def _transform_ternary(s: str) -> str:
    s = s.strip()
    if "?" not in s:
        return s

    p_depth = 0
    t_depth = 0
    first_q = -1
    matching_colon = -1

    for i, ch in enumerate(s):
        if ch == "(":
            p_depth += 1
        elif ch == ")":
            p_depth -= 1
        elif p_depth == 0:
            if ch == "?":
                if first_q == -1:
                    first_q = i
                else:
                    t_depth += 1
            elif ch == ":":
                if first_q != -1:
                    if t_depth == 0:
                        matching_colon = i
                        break
                    else:
                        t_depth -= 1

    if first_q != -1 and matching_colon != -1:
        cond = s[:first_q].strip()
        true_val = s[first_q + 1 : matching_colon].strip()
        false_val = s[matching_colon + 1 :].strip()
        return f"({_transform_ternary(true_val)} if {_transform_ternary(cond)} else {_transform_ternary(false_val)})"

    res = []
    p_depth = 0
    start = -1
    last_end = 0

    for i, ch in enumerate(s):
        if ch == "(":
            if p_depth == 0:
                res.append(s[last_end:i])
                start = i + 1
            p_depth += 1
        elif ch == ")":
            p_depth -= 1
            if p_depth == 0 and start != -1:
                inner = s[start:i]
                res.append(f"({_transform_ternary(inner)})")
                last_end = i + 1

    res.append(s[last_end:])
    return "".join(res)


@lru_cache(maxsize=2048)
def _transform_rule_expr(expr: str) -> str:
    expr = expr.strip()
    expr = re.sub(
        r"\.matches\(\s*(/(?:\\.|[^/\\\r\n])+/[gimsuy]*)\s*\)",
        lambda m: f".matches({json.dumps(m.group(1))})",
        expr,
    )

    str_map: Dict[str, str] = {}

    def _save_str(m):
        tok = f"__STRLIT_{len(str_map)}__"
        str_map[tok] = m.group(0)
        return tok

    s = re.sub(r'("(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\')', _save_str, expr)

    s = re.sub(r"===", "==", s)
    s = re.sub(r"!==", "!=", s)
    s = re.sub(r"&&", " and ", s)
    s = re.sub(r"\|\|", " or ", s)
    s = re.sub(r"(?<![!=<>])!(?![=])", " not ", s)
    s = re.sub(r"\btrue\b", "True", s)
    s = re.sub(r"\bfalse\b", "False", s)
    s = re.sub(r"\bnull\b", "None", s)
    s = re.sub(r"\$([a-zA-Z_][a-zA-Z0-9_]*)", r"\1", s)

    s = _transform_ternary(s)

    for tok, orig in str_map.items():
        s = s.replace(tok, orig)

    return s


def load_rules():
    global RULES
    for path in (RULES_FILE, "rules.json"):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    RULES = json.load(f)
                    return
            except Exception:
                pass

    RULES = {"rules": {".read": True, ".write": True}}
    try:
        _atomic_write_text(RULES_FILE, dumps_str(RULES, indent=2))
    except Exception:
        pass


def load_database():
    if os.path.exists(DB_FILE):
        try:
            with open(DB_FILE, "rb") as f:
                content = f.read().strip()
                if content:
                    DATABASE.clear()
                    try:
                        raw = orjson.loads(content) if orjson is not None else json.loads(content.decode("utf-8", "replace"))
                    except Exception:
                        raw = json.loads(content.decode("utf-8", "replace"))
                    loaded = normalize_firebase_data(raw)
                    if isinstance(loaded, dict):
                        DATABASE.update(loaded)
        except Exception:
            DATABASE.clear()


def _write_db_sync(snapshot_bytes: bytes) -> bool:
    try:
        _atomic_write_bytes(DB_FILE, snapshot_bytes)
        return True
    except Exception:
        return False


async def flush_local() -> bool:
    global DB_DIRTY, CLOUD_DIRTY
    snapshot_bytes = None
    async with db_lock:
        if DB_DIRTY:
            DB_DIRTY = False
            snapshot_bytes = dumps_bytes(_persistent_view(DATABASE))

    if snapshot_bytes is None:
        return True

    ok = await asyncio.to_thread(_write_db_sync, snapshot_bytes)
    if ok:
        CLOUD_DIRTY = True
        return True
    async with db_lock:
        DB_DIRTY = True
    return False


async def flush_cloud() -> bool:
    global CLOUD_DIRTY
    if not CLOUD_DIRTY:
        return True
    CLOUD_DIRTY = False
    ok = await run_state_sync("push", files_to_push=["db.json"])
    if not ok:
        CLOUD_DIRTY = True
    return ok


async def flush_now():
    await flush_local()
    await flush_cloud()


async def state_flusher():
    last_cloud = time.monotonic()
    while True:
        await asyncio.sleep(LOCAL_FLUSH_INTERVAL)
        try:
            await flush_local()
            if time.monotonic() - last_cloud >= CLOUD_SYNC_INTERVAL:
                await flush_cloud()
                last_cloud = time.monotonic()
        except Exception:
            pass


async def _raw_send(ws: WebSocket, text: str) -> bool:
    try:
        await asyncio.wait_for(ws.send_text(text), timeout=10.0)
        return True
    except Exception:
        return False


async def _safe_close_ws(ws: WebSocket, code: int = status.WS_1008_POLICY_VIOLATION):
    try:
        await ws.close(code=code)
    except Exception:
        pass


def _drop_ws(ws: WebSocket):
    active_websockets.discard(ws)
    sub_remove_ws(ws)


def _send_ws_safe(ws: WebSocket, text: str) -> bool:
    q = ws_queues.get(ws)
    if q is None:
        return False
    try:
        q.put_nowait(text)
        return True
    except asyncio.QueueFull:
        ws_queues.pop(ws, None)
        _drop_ws(ws)
        while not q.empty():
            try:
                q.get_nowait()
            except Exception:
                break
        try:
            q.put_nowait(None)
        except Exception:
            pass
        asyncio.create_task(_safe_close_ws(ws, status.WS_1008_POLICY_VIOLATION))
        return False


async def _ws_writer(ws: WebSocket, q: asyncio.Queue):
    try:
        while True:
            text = await q.get()
            if text is None:
                break
            if not await _raw_send(ws, text):
                break
    finally:
        if ws_queues.get(ws) is q:
            ws_queues.pop(ws, None)
        _drop_ws(ws)
        try:
            await ws.close()
        except Exception:
            pass


def _parse_bound(v: Any) -> Any:
    if v is None:
        return None
    if isinstance(v, (int, float, bool)):
        return v
    try:
        return json.loads(v)
    except Exception:
        return str(v).strip('"\'')


def _firebase_sort_key(val: Any) -> tuple:
    if val is None:
        return (0, 0)
    if isinstance(val, bool):
        return (1, 1 if val else 0)
    if isinstance(val, (int, float)):
        return (2, float(val))
    if isinstance(val, str):
        return (3, val)
    return (4, dumps_str(val))


def _extract_sort_val(k: str, v: Any, ob: str) -> Any:
    if ob == "$key":
        return k
    if ob == "$value":
        return v
    if isinstance(v, dict):
        return v.get(ob)
    return None


def _get_sorted_list_locked(path_key: str, data: dict, ob: str, use_cache: bool) -> List[tuple]:
    if use_cache:
        bucket = INDEX_CACHE.get(path_key)
        if bucket is not None and ob in bucket:
            return bucket[ob]

    temp_list = [(_extract_sort_val(k, v, ob), k, v) for k, v in data.items()]
    temp_list.sort(key=lambda x: (_firebase_sort_key(x[0]), str(x[1])))

    if use_cache:
        if path_key not in INDEX_CACHE and len(INDEX_CACHE) >= MAX_INDEX_CACHE:
            INDEX_CACHE.pop(next(iter(INDEX_CACHE)), None)
        INDEX_CACHE.setdefault(path_key, {})[ob] = temp_list

    return temp_list


def _apply_query_from_sorted(sorted_data: List[tuple], q: Dict[str, Any]) -> List[Tuple[str, Any]]:
    try:
        lf = int(q.get("limitToFirst") or 0)
        ll = int(q.get("limitToLast") or 0)
    except Exception:
        lf, ll = 0, 0

    st_val = _parse_bound(q.get("startAt"))
    ed_val = _parse_bound(q.get("endAt"))
    eq_val = _parse_bound(q.get("equalTo"))

    st_key = _firebase_sort_key(st_val) if st_val is not None else None
    ed_key = _firebase_sort_key(ed_val) if ed_val is not None else None

    filtered: List[Tuple[str, Any]] = []
    for item_val, k, v in sorted_data:
        if eq_val is not None and not _values_equal(item_val, eq_val):
            continue
        if st_key is not None and _firebase_sort_key(item_val) < st_key:
            continue
        if ed_key is not None and _firebase_sort_key(item_val) > ed_key:
            continue
        filtered.append((k, v))

    if lf > 0:
        filtered = filtered[:lf]
    elif ll > 0:
        filtered = filtered[-ll:]

    return filtered


def _limit_snapshot_locked(data: Any, q: Optional[Dict[str, Any]], path_key: str = "", use_cache: bool = False) -> Any:
    if not isinstance(data, dict) or not isinstance(q, dict) or not q:
        return data

    try:
        lf = int(q.get("limitToFirst") or 0)
        ll = int(q.get("limitToLast") or 0)
    except Exception:
        lf, ll = 0, 0

    ob = str(q.get("orderBy") or "$key").strip('"\'')
    st_val = _parse_bound(q.get("startAt"))
    ed_val = _parse_bound(q.get("endAt"))
    eq_val = _parse_bound(q.get("equalTo"))

    if lf <= 0 and ll <= 0 and st_val is None and ed_val is None and eq_val is None:
        return data

    if ob == "$key" and st_val is None and ed_val is None and eq_val is None:
        if ll > 0 and lf <= 0:
            keys = heapq.nlargest(ll, data.keys())
            return {k: data[k] for k in sorted(keys)}
        if lf > 0 and ll <= 0:
            keys = heapq.nsmallest(lf, data.keys())
            return {k: data[k] for k in sorted(keys)}

    sorted_data = _get_sorted_list_locked(path_key, data, ob, use_cache=use_cache)
    return dict(_apply_query_from_sorted(sorted_data, q))


def _filtered_keys_locked(path_key: str, data: dict, q: Dict[str, Any]) -> set:
    try:
        lf = int(q.get("limitToFirst") or 0)
        ll = int(q.get("limitToLast") or 0)
    except Exception:
        lf, ll = 0, 0

    ob = str(q.get("orderBy") or "$key").strip('"\'')
    st_val = _parse_bound(q.get("startAt"))
    ed_val = _parse_bound(q.get("endAt"))
    eq_val = _parse_bound(q.get("equalTo"))

    if lf <= 0 and ll <= 0 and st_val is None and ed_val is None and eq_val is None:
        return set(data.keys())

    if ob == "$key" and st_val is None and ed_val is None and eq_val is None:
        if ll > 0 and lf <= 0:
            return set(heapq.nlargest(ll, data.keys()))
        if lf > 0 and ll <= 0:
            return set(heapq.nsmallest(lf, data.keys()))

    sorted_data = _get_sorted_list_locked(path_key, data, ob, use_cache=True)
    return {k for k, _ in _apply_query_from_sorted(sorted_data, q)}


async def _get_filtered_keys(
    sub_path: str,
    sub_parts: List[str],
    q_spec: Dict[str, Any],
    query_cache: Dict[tuple, set],
) -> set:
    q_key = (sub_path, tuple(sorted((k, str(v)) for k, v in q_spec.items())))
    if q_key in query_cache:
        return query_cache[q_key]
    async with db_lock:
        raw_parent = get_nested(DATABASE, sub_parts) if sub_parts else DATABASE
        if isinstance(raw_parent, dict):
            keys = _filtered_keys_locked(sub_path, raw_parent, q_spec)
        else:
            keys = set()
    query_cache[q_key] = keys
    return keys


def _filter_patch_by_keys(patch_data: Dict[str, Any], allowed_keys: set) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in patch_data.items():
        k_clean = str(k).strip("/")
        if not k_clean:
            continue
        top_key = k_clean.split("/", 1)[0]
        if v is None or top_key in allowed_keys:
            out[k] = v
    return out


async def broadcaster_worker():
    global broadcast_queue
    while True:
        item = await broadcast_queue.get()
        if item is None:
            break
        clean_target, value, event_type, ts = item
        if not has_any_subscribers():
            continue

        target_parts = [p for p in clean_target.split("/") if p] if clean_target else []
        payload_cache: Dict[tuple, str] = {}
        query_cache: Dict[tuple, set] = {}

        def get_serialized(rel_path: str, evt: str, data_val: Any) -> str:
            cache_key = (rel_path, evt, id(data_val))
            if cache_key not in payload_cache:
                payload_cache[cache_key] = dumps_str(
                    {"path": rel_path, "event": evt, "data": data_val, "serverTime": ts}
                )
            return payload_cache[cache_key]

        async def deliver_child(sub_path: str, sub_parts: List[str], rel_path: str, sock_items: list):
            child_key = rel_path.split("/", 1)[0]
            for ws, q_spec in sock_items:
                if q_spec and event_type != "delete":
                    allowed_keys = await _get_filtered_keys(sub_path, sub_parts, q_spec, query_cache)
                    if child_key not in allowed_keys:
                        continue
                _send_ws_safe(ws, get_serialized(rel_path, event_type, value))

        async def deliver_exact(sub_path: str, sub_parts: List[str], sock_items: list):
            for ws, q_spec in sock_items:
                if q_spec and isinstance(value, dict):
                    if event_type == "patch":
                        allowed_keys = await _get_filtered_keys(sub_path, sub_parts, q_spec, query_cache)
                        filtered_patch = _filter_patch_by_keys(value, allowed_keys)
                        if not filtered_patch:
                            continue
                        _send_ws_safe(
                            ws,
                            dumps_str({"path": "", "event": "patch", "data": filtered_patch, "serverTime": ts}),
                        )
                    else:
                        async with db_lock:
                            filtered_val = _limit_snapshot_locked(value, q_spec, sub_path, use_cache=False)
                        _send_ws_safe(
                            ws,
                            dumps_str({"path": "", "event": event_type, "data": filtered_val, "serverTime": ts}),
                        )
                else:
                    _send_ws_safe(ws, get_serialized("", event_type, value))

        async def deliver_descendant(sub_parts: List[str], sock_items: list):
            sub_path = "/".join(sub_parts)
            rel_parts = sub_parts[len(target_parts) :]
            rel_sub_prefix = "/".join(rel_parts)

            if event_type == "patch" and isinstance(value, dict):
                matching_patch: Optional[Dict[str, Any]] = {}
                sub_touched = False
                for k, v in value.items():
                    k_clean = str(k).strip("/")
                    if not k_clean:
                        continue
                    if k_clean == rel_sub_prefix:
                        sub_touched = True
                        matching_patch = None
                        break
                    elif k_clean.startswith(rel_sub_prefix + "/"):
                        sub_touched = True
                        if matching_patch is not None:
                            matching_patch[k_clean[len(rel_sub_prefix) + 1 :]] = v
                    elif rel_sub_prefix.startswith(k_clean + "/"):
                        sub_touched = True
                        matching_patch = None
                        break

                if not sub_touched:
                    return

                if matching_patch is not None and matching_patch:
                    for ws, q_spec in sock_items:
                        if q_spec:
                            allowed_keys = await _get_filtered_keys(sub_path, sub_parts, q_spec, query_cache)
                            fp = _filter_patch_by_keys(matching_patch, allowed_keys)
                            if not fp:
                                continue
                            _send_ws_safe(
                                ws,
                                dumps_str({"path": "", "event": "patch", "data": fp, "serverTime": ts}),
                            )
                        else:
                            _send_ws_safe(
                                ws,
                                dumps_str({"path": "", "event": "patch", "data": matching_patch, "serverTime": ts}),
                            )
                else:
                    async with db_lock:
                        raw_sub = get_nested(DATABASE, sub_parts)
                        sub_base = raw_sub
                        no_q_payload = dumps_str(
                            {"path": "", "event": "put" if sub_base is not None else "delete", "data": sub_base, "serverTime": ts}
                        ) if any(q is None for _, q in sock_items) else None
                        q_payloads = {}
                        for ws, q_spec in sock_items:
                            if q_spec is not None and isinstance(sub_base, dict):
                                qk = tuple(sorted((k, str(v)) for k, v in q_spec.items()))
                                if qk not in q_payloads:
                                    fv = _limit_snapshot_locked(sub_base, q_spec, sub_path, use_cache=True)
                                    q_payloads[qk] = dumps_str(
                                        {"path": "", "event": "put", "data": fv, "serverTime": ts}
                                    )
                    for ws, q_spec in sock_items:
                        if q_spec is not None and isinstance(sub_base, dict):
                            qk = tuple(sorted((k, str(v)) for k, v in q_spec.items()))
                            _send_ws_safe(ws, q_payloads[qk])
                        else:
                            _send_ws_safe(ws, no_q_payload)
            elif isinstance(value, dict):
                sub_data = get_nested(value, rel_parts)
                for ws, q_spec in sock_items:
                    if q_spec and isinstance(sub_data, dict):
                        async with db_lock:
                            fv = _limit_snapshot_locked(sub_data, q_spec, sub_path, use_cache=False)
                        _send_ws_safe(
                            ws,
                            dumps_str({"path": "", "event": "put", "data": fv, "serverTime": ts}),
                        )
                    else:
                        _send_ws_safe(
                            ws,
                            dumps_str(
                                {"path": "", "event": "put" if sub_data is not None else "delete", "data": sub_data, "serverTime": ts}
                            ),
                        )
            else:
                del_payload = get_serialized("", "delete", None)
                for ws, _ in sock_items:
                    _send_ws_safe(ws, del_payload)

        node = SUB_ROOT
        if not target_parts:
            if node.subs:
                await deliver_exact("", [], list(node.subs.items()))
        else:
            if node.subs:
                await deliver_child("", [], clean_target, list(node.subs.items()))
            for i, part in enumerate(target_parts):
                node = node.children.get(part)
                if node is None:
                    break
                if node.subs:
                    sub_parts = target_parts[: i + 1]
                    sub_path = "/".join(sub_parts)
                    if i < len(target_parts) - 1:
                        rel_path = "/".join(target_parts[i + 1 :])
                        await deliver_child(sub_path, sub_parts, rel_path, list(node.subs.items()))
                    else:
                        await deliver_exact(sub_path, sub_parts, list(node.subs.items()))

        if node is not None and node.children:
            stack: List[Tuple[List[str], _SubNode]] = [
                (target_parts + [k], child) for k, child in list(node.children.items())
            ]
            while stack:
                d_parts, d_node = stack.pop()
                if d_node.subs:
                    await deliver_descendant(d_parts, list(d_node.subs.items()))
                if d_node.children:
                    for ck, cnode in list(d_node.children.items()):
                        stack.append((d_parts + [ck], cnode))


@asynccontextmanager
async def lifespan(app: FastAPI):
    global broadcast_queue
    broadcast_queue = asyncio.Queue(maxsize=5000)
    await run_state_sync("pull")
    load_rules()
    load_database()

    flusher_task = asyncio.create_task(state_flusher())
    broadcaster_task = asyncio.create_task(broadcaster_worker())
    try:
        yield
    finally:
        flusher_task.cancel()
        if broadcast_queue is not None:
            await broadcast_queue.put(None)
        try:
            await flusher_task
        except asyncio.CancelledError:
            pass
        try:
            await broadcaster_task
        except Exception:
            pass
        await flush_now()


app = FastAPI(title="Realtime Database", lifespan=lifespan)

app.add_middleware(GZipMiddleware, minimum_size=500)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["ETag"],
)


async def save_db(affected_paths: Optional[List[List[str]]] = None):
    global DB_DIRTY
    if not affected_paths or not EPHEMERAL_ROOTS:
        DB_DIRTY = True
        return
    for p in affected_paths:
        if not _is_ephemeral_path(p):
            DB_DIRTY = True
            return


def _write_rules_sync():
    _atomic_write_text(RULES_FILE, dumps_str(RULES, indent=2))


async def save_rules_file():
    await asyncio.to_thread(_write_rules_sync)
    asyncio.create_task(run_state_sync("push", files_to_push=["rules.json"]))


def delete_nested(data: dict, path_parts: List[str]) -> bool:
    if not path_parts or not isinstance(data, dict):
        return False
    part = path_parts[0]
    if part not in data:
        return False
    if len(path_parts) == 1:
        del data[part]
        return True
    child = data[part]
    if not isinstance(child, dict):
        return False
    deleted = delete_nested(child, path_parts[1:])
    if deleted and not child:
        del data[part]
    return deleted


def set_nested_clean(data: dict, path_parts: List[str], cleaned: Any):
    if not path_parts:
        data.clear()
        if isinstance(cleaned, dict):
            data.update(cleaned)
        elif cleaned is not None:
            data["data"] = cleaned
        return
    if cleaned is None:
        delete_nested(data, path_parts)
        return
    current = data
    for part in path_parts[:-1]:
        nxt = current.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            current[part] = nxt
        current = nxt
    current[path_parts[-1]] = cleaned


def invalidate_cache(path_parts: List[str]):
    if not INDEX_CACHE:
        return
    path = "/".join(path_parts)
    if not path:
        INDEX_CACHE.clear()
        return
    prefix = path + "/"
    keys_to_del = [k for k in INDEX_CACHE if k == path or k.startswith(prefix) or path.startswith(k + "/")]
    for k in keys_to_del:
        del INDEX_CACHE[k]


def find_file_record_paths(node: Any, clean_name: str, current_path: Optional[List[str]] = None) -> List[List[str]]:
    if current_path is None:
        current_path = []
    matched_paths: List[List[str]] = []
    if isinstance(node, dict):
        if node.get("filename") == clean_name and isinstance(node.get("url"), str) and "/uploads/" in node["url"]:
            matched_paths.append(current_path)
        else:
            for k, v in node.items():
                matched_paths.extend(find_file_record_paths(v, clean_name, current_path + [str(k)]))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            matched_paths.extend(find_file_record_paths(item, clean_name, current_path + [str(idx)]))
    return matched_paths


def collect_associated_files(node: Any, local_out: List[str], cloud_out: List[str]):
    if isinstance(node, dict):
        if (
            "filename" in node
            and isinstance(node["filename"], str)
            and isinstance(node.get("url"), str)
            and f"/uploads/{os.path.basename(node['filename'])}" in node["url"]
            and "id" in node
            and "timestamp" in node
        ):
            fname = os.path.basename(node["filename"])
            local_out.append(os.path.join(UPLOADS_DIR, fname))
            cloud_out.append(f"uploads/{fname}")
        for val in node.values():
            collect_associated_files(val, local_out, cloud_out)
    elif isinstance(node, list):
        for item in node:
            collect_associated_files(item, local_out, cloud_out)


def _build_post_write_root(path_parts: List[str], cleaned_payload: Any, is_patch: bool = False) -> Any:
    virtual: Any = DATABASE
    if is_patch and isinstance(cleaned_payload, dict):
        for rel_key, val in cleaned_payload.items():
            rel_parts = [p for p in str(rel_key).strip("/").split("/") if p]
            full_parts = path_parts + rel_parts
            if not full_parts:
                continue
            virtual = _with_set(virtual, full_parts, val) or {}
        return virtual

    if not path_parts:
        if isinstance(cleaned_payload, dict):
            return cleaned_payload
        return {"data": cleaned_payload} if cleaned_payload is not None else {}
    return _with_set(virtual, path_parts, cleaned_payload) or {}


def eval_firebase_expr(
    expr: Any,
    data_val: Any,
    new_data_val: Any,
    wildcards: Dict[str, str],
    auth: Optional[AuthContext] = None,
    root_val: Any = None,
    new_root_val: Any = None,
    current_path: Optional[List[str]] = None,
) -> bool:
    if isinstance(expr, bool):
        return expr
    if not isinstance(expr, str):
        return False

    transformed = _transform_rule_expr(expr)

    names = {
        "now": server_now_ms(),
        "data": RuleDataSnapshot(data_val, root_val, current_path),
        "newData": RuleDataSnapshot(new_data_val, new_root_val, current_path),
        "root": RuleDataSnapshot(root_val, root_val, []),
        "auth": auth,
    }
    for k, v in wildcards.items():
        names[k] = v
        names[k.lstrip("$")] = v
    safe_functions = {"len": len, "int": int, "float": float, "str": str, "bool": bool}
    try:
        evaluator = SafeRuleEval(names=names, functions=safe_functions)
        return bool(evaluator.eval(transformed))
    except Exception:
        return False


def check_read_permission(path_parts: List[str], auth: Optional[AuthContext] = None) -> bool:
    current_rule = RULES.get("rules", {})
    wildcards: Dict[str, str] = {}
    root_val = DATABASE
    if ".read" in current_rule:
        if eval_firebase_expr(current_rule[".read"], root_val, None, wildcards, auth, root_val, root_val, []):
            return True
    for i, part in enumerate(path_parts):
        if not isinstance(current_rule, dict):
            break
        current_sub_path = path_parts[: i + 1]
        data_val = get_nested(DATABASE, current_sub_path)
        matched_key = part if part in current_rule else None
        if matched_key is None:
            for k in current_rule.keys():
                if k.startswith("$"):
                    matched_key = k
                    wildcards[k] = part
                    break
        if matched_key:
            current_rule = current_rule[matched_key]
            if isinstance(current_rule, dict) and ".read" in current_rule:
                if eval_firebase_expr(
                    current_rule[".read"], data_val, None, wildcards, auth, root_val, root_val, current_sub_path
                ):
                    return True
        else:
            break
    return False


def check_write_permission(
    path_parts: List[str],
    cleaned_payload: Any,
    auth: Optional[AuthContext] = None,
    is_patch: bool = False,
    new_root_val: Any = None,
) -> bool:
    current_rule = RULES.get("rules", {})
    wildcards: Dict[str, str] = {}
    root_val = DATABASE
    if new_root_val is None:
        new_root_val = _build_post_write_root(path_parts, cleaned_payload, is_patch=is_patch)
    if ".write" in current_rule:
        if eval_firebase_expr(
            current_rule[".write"], root_val, new_root_val, wildcards, auth, root_val, new_root_val, []
        ):
            return True
    for i, part in enumerate(path_parts):
        if not isinstance(current_rule, dict):
            break
        current_sub_path = path_parts[: i + 1]
        data_val = get_nested(DATABASE, current_sub_path)
        matched_key = part if part in current_rule else None
        if matched_key is None:
            for k in current_rule.keys():
                if k.startswith("$"):
                    matched_key = k
                    wildcards[k] = part
                    break
        if matched_key:
            current_rule = current_rule[matched_key]
            if isinstance(current_rule, dict) and ".write" in current_rule:
                target_new = get_nested(new_root_val, current_sub_path)
                if eval_firebase_expr(
                    current_rule[".write"],
                    data_val,
                    target_new,
                    wildcards,
                    auth,
                    root_val,
                    new_root_val,
                    current_sub_path,
                ):
                    return True
        else:
            break
    return False


def _can_pre_reject_upload(path_parts: List[str], auth: Optional[AuthContext]) -> bool:
    current_rule = RULES.get("rules", {})
    exprs: List[Any] = []
    if ".write" in current_rule:
        exprs.append(current_rule[".write"])
    for part in path_parts:
        if not isinstance(current_rule, dict):
            break
        matched_key = part if part in current_rule else None
        if matched_key is None:
            for k in current_rule.keys():
                if k.startswith("$"):
                    matched_key = k
                    break
        if matched_key:
            current_rule = current_rule[matched_key]
            if isinstance(current_rule, dict) and ".write" in current_rule:
                exprs.append(current_rule[".write"])
        else:
            break
    if not exprs:
        return True
    for e in exprs:
        if isinstance(e, str) and "newData" in e:
            return False
    return not check_write_permission(path_parts, None, auth, is_patch=False)


def validate_rules_recursively(
    rule_node: Any,
    data_node: Any,
    wildcards: Dict[str, str],
    auth: Optional[AuthContext] = None,
    root_val: Any = None,
    new_root_val: Any = None,
    current_path: Optional[List[str]] = None,
) -> bool:
    if not isinstance(rule_node, dict) or data_node is None:
        return True
    if ".validate" in rule_node:
        expr = rule_node[".validate"]
        existing_node = get_nested(root_val, current_path) if (isinstance(root_val, dict) and current_path) else None
        if not eval_firebase_expr(
            expr, existing_node, data_node, wildcards, auth, root_val, new_root_val, current_path
        ):
            return False
    if isinstance(data_node, dict):
        for k, v in data_node.items():
            matched_rule = rule_node.get(k)
            next_wildcards = dict(wildcards)
            if matched_rule is None:
                for rk in rule_node.keys():
                    if rk.startswith("$"):
                        matched_rule = rule_node[rk]
                        next_wildcards[rk] = str(k)
                        break
            if matched_rule and isinstance(matched_rule, dict):
                next_path = (current_path or []) + [str(k)]
                if not validate_rules_recursively(
                    matched_rule, v, next_wildcards, auth, root_val, new_root_val, next_path
                ):
                    return False
    return True


def check_validation(
    path_parts: List[str],
    cleaned_payload: Any,
    auth: Optional[AuthContext] = None,
    is_patch: bool = False,
    new_root_val: Any = None,
) -> bool:
    rules_root = RULES.get("rules", {})
    if not isinstance(rules_root, dict):
        return True

    root_val = DATABASE
    if new_root_val is None:
        new_root_val = _build_post_write_root(path_parts, cleaned_payload, is_patch=is_patch)

    wildcards: Dict[str, str] = {}
    current_rule = rules_root

    if ".validate" in current_rule and new_root_val is not None:
        if not eval_firebase_expr(
            current_rule[".validate"],
            root_val,
            new_root_val,
            wildcards,
            auth,
            root_val,
            new_root_val,
            [],
        ):
            return False

    for i, part in enumerate(path_parts):
        if not isinstance(current_rule, dict):
            break
        matched_key = part if part in current_rule else None
        if matched_key is None:
            for k in current_rule.keys():
                if k.startswith("$"):
                    matched_key = k
                    wildcards[k] = part
                    break
        if not matched_key:
            return True
        current_rule = current_rule[matched_key]
        if not isinstance(current_rule, dict):
            return True
        if i < len(path_parts) - 1:
            current_sub_path = path_parts[: i + 1]
            ancestor_new = get_nested(new_root_val, current_sub_path)
            ancestor_old = get_nested(root_val, current_sub_path)
            if ".validate" in current_rule and ancestor_new is not None:
                if not eval_firebase_expr(
                    current_rule[".validate"],
                    ancestor_old,
                    ancestor_new,
                    wildcards,
                    auth,
                    root_val,
                    new_root_val,
                    current_sub_path,
                ):
                    return False

    target_payload = get_nested(new_root_val, path_parts) if path_parts else (new_root_val or None)
    return validate_rules_recursively(
        current_rule, target_payload, wildcards, auth, root_val, new_root_val, path_parts
    )


def get_index_configuration(path_parts: List[str]) -> Any:
    current = RULES.get("rules", {})
    for part in path_parts:
        if not isinstance(current, dict):
            return None
        if part in current:
            current = current[part]
        else:
            matched = None
            for k in current.keys():
                if k.startswith("$"):
                    matched = k
                    break
            if matched:
                current = current[matched]
            else:
                return None
    if isinstance(current, dict):
        return current.get(".indexOn")
    return None


async def broadcast(path: str, value: Any, event_type: str = "put"):
    if broadcast_queue is not None and has_any_subscribers():
        item = (path.strip("/"), value, event_type, server_now_ms())
        try:
            broadcast_queue.put_nowait(item)
        except asyncio.QueueFull:
            await broadcast_queue.put(item)


async def apply_mutation(
    action: str,
    path_parts: List[str],
    payload: Any = None,
    auth: Optional[AuthContext] = None,
    if_match: Optional[str] = None,
    include_etag: bool = False,
    emit_broadcast: bool = True,
) -> Dict[str, Any]:
    local_files: List[str] = []
    cloud_files: List[str] = []
    broadcast_args: Optional[Tuple[str, Any, str]] = None
    result: Dict[str, Any] = {"ok": True, "changed": False, "path": "/".join(path_parts)}

    async with db_lock:
        now_ms = server_now_ms()
        if action == "push":
            push_id = generate_push_id()
            target_parts = path_parts + [push_id]
            clean_t = "/".join(target_parts)
            cleaned = normalize_firebase_data(resolve_server_values(payload, None, now_ms))
            new_root = _build_post_write_root(target_parts, cleaned, is_patch=False)
            if not check_write_permission(target_parts, cleaned, auth, is_patch=False, new_root_val=new_root):
                return {"ok": False, "status_code": status.HTTP_403_FORBIDDEN, "error": "Permission denied"}
            if not check_validation(target_parts, cleaned, auth, is_patch=False, new_root_val=new_root):
                return {"ok": False, "status_code": status.HTTP_403_FORBIDDEN, "error": "Validation failed"}
            result["name"] = push_id
            result["path"] = clean_t
            if cleaned is not None:
                set_nested_clean(DATABASE, target_parts, cleaned)
                invalidate_cache(target_parts)
                await save_db([target_parts])
                result["changed"] = True
                result["data"] = cleaned
                if emit_broadcast and has_any_subscribers():
                    broadcast_args = (clean_t, fast_clone(cleaned), "put")

        elif action == "put":
            clean_t = "/".join(path_parts)
            current_data = get_nested(DATABASE, path_parts) if path_parts else DATABASE
            if if_match and generate_etag(current_data) != if_match:
                return {"ok": False, "status_code": 412, "error": "Precondition Failed (ETag mismatch)"}
            cleaned = normalize_firebase_data(resolve_server_values(payload, current_data, now_ms))
            if _values_equal(current_data, cleaned):
                result["data"] = cleaned
                if include_etag:
                    result["etag"] = generate_etag(cleaned)
            else:
                new_root = _build_post_write_root(path_parts, cleaned, is_patch=False)
                if not check_write_permission(path_parts, cleaned, auth, is_patch=False, new_root_val=new_root):
                    return {"ok": False, "status_code": status.HTTP_403_FORBIDDEN, "error": "Permission denied"}
                if not check_validation(path_parts, cleaned, auth, is_patch=False, new_root_val=new_root):
                    return {"ok": False, "status_code": status.HTTP_403_FORBIDDEN, "error": "Validation failed"}
                if cleaned is None:
                    if not path_parts:
                        collect_associated_files(DATABASE, local_files, cloud_files)
                        DATABASE.clear()
                    else:
                        if current_data is not None:
                            collect_associated_files(current_data, local_files, cloud_files)
                        delete_nested(DATABASE, path_parts)
                else:
                    set_nested_clean(DATABASE, path_parts, cleaned)
                invalidate_cache(path_parts)
                await save_db([path_parts])
                result["changed"] = True
                result["data"] = cleaned
                if include_etag:
                    result["etag"] = generate_etag(cleaned)
                if emit_broadcast and has_any_subscribers():
                    broadcast_args = (clean_t, fast_clone(cleaned), "delete" if cleaned is None else "put")

        elif action == "patch":
            if not isinstance(payload, dict):
                return {"ok": False, "status_code": status.HTTP_400_BAD_REQUEST, "error": "Data must be a dictionary"}
            clean_t = "/".join(path_parts)
            current_data = get_nested(DATABASE, path_parts) if path_parts else DATABASE
            if if_match and generate_etag(current_data) != if_match:
                return {"ok": False, "status_code": 412, "error": "Precondition Failed (ETag mismatch)"}
            normalized_patch: Dict[str, Any] = {}
            affected_paths: List[List[str]] = []
            for k, v in payload.items():
                rel_parts = [p for p in str(k).strip("/").split("/") if p]
                t_parts = path_parts + rel_parts
                if not t_parts:
                    continue
                existing = get_nested(DATABASE, t_parts)
                val = normalize_firebase_data(resolve_server_values(v, existing, now_ms))
                if not _values_equal(existing, val):
                    clean_k = _clean_str(str(k))
                    normalized_patch[clean_k] = val
                    affected_paths.append(t_parts)
            if not normalized_patch:
                result["data"] = {}
            else:
                new_root = _build_post_write_root(path_parts, normalized_patch, is_patch=True)
                if not check_write_permission(path_parts, normalized_patch, auth, is_patch=True, new_root_val=new_root):
                    return {"ok": False, "status_code": status.HTTP_403_FORBIDDEN, "error": "Permission denied"}
                if not check_validation(path_parts, normalized_patch, auth, is_patch=True, new_root_val=new_root):
                    return {"ok": False, "status_code": status.HTTP_403_FORBIDDEN, "error": "Validation failed"}
                for rel_key, val in normalized_patch.items():
                    rel_parts = [p for p in str(rel_key).strip("/").split("/") if p]
                    t_parts = path_parts + rel_parts
                    if not t_parts:
                        continue
                    if val is None:
                        target = get_nested(DATABASE, t_parts)
                        if target is not None:
                            collect_associated_files(target, local_files, cloud_files)
                        delete_nested(DATABASE, t_parts)
                    else:
                        set_nested_clean(DATABASE, t_parts, val)
                    invalidate_cache(t_parts)
                invalidate_cache(path_parts)
                await save_db(affected_paths)
                result["changed"] = True
                result["data"] = normalized_patch
                if emit_broadcast and has_any_subscribers():
                    broadcast_args = (clean_t, fast_clone(normalized_patch), "patch")

        elif action == "delete":
            clean_t = "/".join(path_parts)
            current_data = get_nested(DATABASE, path_parts) if path_parts else DATABASE
            if current_data is None:
                result["data"] = None
            else:
                if if_match and generate_etag(current_data) != if_match:
                    return {"ok": False, "status_code": 412, "error": "Precondition Failed (ETag mismatch)"}
                new_root = _build_post_write_root(path_parts, None, is_patch=False)
                if not check_write_permission(path_parts, None, auth, is_patch=False, new_root_val=new_root):
                    return {"ok": False, "status_code": status.HTTP_403_FORBIDDEN, "error": "Permission denied"}
                if not path_parts:
                    collect_associated_files(DATABASE, local_files, cloud_files)
                    DATABASE.clear()
                else:
                    collect_associated_files(current_data, local_files, cloud_files)
                    delete_nested(DATABASE, path_parts)
                invalidate_cache(path_parts)
                await save_db([path_parts])
                result["changed"] = True
                result["data"] = None
                if emit_broadcast and has_any_subscribers():
                    broadcast_args = (clean_t, None, "delete")

    _cleanup_files_bg(local_files, cloud_files)
    if broadcast_args is not None:
        await broadcast(*broadcast_args)
    return result


async def execute_disconnect_ops(ops_map: Dict[str, tuple], auth: Optional[AuthContext]):
    if not ops_map:
        return
    for target_clean, (action, payload) in ops_map.items():
        path_parts = [p for p in target_clean.strip("/").split("/") if p]
        if action in ("put", "patch", "delete"):
            await apply_mutation(action=action, path_parts=path_parts, payload=payload, auth=auth)


HTML_CONSOLE = """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Realtime Database</title>
    <script src="https://cdn.tailwindcss.com"></script>
    <style>
        body { font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; background: #ffffff; color: #202124; }
        .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace; }
        .node-row:hover .actions { display: inline-flex; }
        .actions { display: none; }
        .node-row { font-family: ui-monospace, monospace; font-size: 13px; color: #3c4043; }
        .node-toggle { display: inline-block; width: 14px; text-align: center; color: #80868b; font-size: 11px; transition: transform .15s ease; flex-shrink: 0; }
        .node-toggle.open { transform: rotate(90deg); }
        .node-dash { color: #9aa0a6; margin: 0 6px; flex-shrink: 0; }
        .tree-line { border-left: 1px dotted #cfd2d6; }
        .no-scrollbar::-webkit-scrollbar { display: none; }
        .no-scrollbar { -ms-overflow-style: none; scrollbar-width: none; }
    </style>
</head>
<body class="h-screen flex flex-col overflow-hidden text-slate-800">
    <header class="bg-white border-b border-gray-200 px-6 pt-3.5 pb-0 flex flex-col gap-2 shadow-xs">
        <div class="flex items-center justify-between">
            <h1 class="text-xl font-normal tracking-tight text-gray-800">Realtime Database</h1>
        </div>
        <div class="flex gap-8 text-sm font-medium mt-2">
            <button id="tab-data-btn" onclick="switchTab('data')" class="pb-2 border-b-2 border-blue-600 text-blue-600">Data</button>
            <button id="tab-rules-btn" onclick="switchTab('rules')" class="pb-2 border-b-2 border-transparent text-gray-500 hover:text-gray-700">Rules</button>
            <button id="tab-backups-btn" onclick="switchTab('backups')" class="pb-2 border-b-2 border-transparent text-gray-500 hover:text-gray-700">Backups</button>
        </div>
    </header>

    <div id="data-toolbar" class="bg-gray-50 border-b border-gray-200 px-6 py-2.5 flex items-center justify-between gap-3 text-xs">
        <div class="flex items-center gap-2 bg-white border border-gray-300 rounded-md px-3 py-1.5 shadow-xs text-gray-700 mono flex-1 min-w-0 max-w-2xl">
            <div class="overflow-x-auto whitespace-nowrap flex-1 min-w-0 no-scrollbar">
                <span id="base-endpoint" class="font-medium text-gray-800 select-all">https://.../</span>
            </div>
            <button id="copy-btn" onclick="copyUrl()" title="Copy URL" class="ml-2 text-gray-400 hover:text-gray-700 shrink-0">
                <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                  <path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"></path>
                </svg>
            </button>
        </div>
        <div class="flex items-center gap-2 shrink-0">
            <button onclick="openModal('add', '')" class="bg-blue-600 hover:bg-blue-700 text-white font-medium px-3 py-1.5 rounded-md flex items-center gap-1.5 shadow-xs transition">
                <svg class="w-3.5 h-3.5" fill="currentColor" viewBox="0 0 24 24"><path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z"/></svg>
                <span>Add node</span>
            </button>
            <div class="relative">
                <button onclick="toggleMenu()" class="w-8 h-8 rounded-full hover:bg-gray-200 flex items-center justify-center text-gray-600">
                    <svg class="w-4 h-4" fill="currentColor" viewBox="0 0 24 24"><path d="M12 8c1.1 0 2-.9 2-2s-.9-2-2-2-2 .9-2 2 .9 2 2 2zm0 2c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2zm0 6c-1.1 0-2 .9-2 2s.9 2 2 2 2-.9 2-2-.9-2-2-2z"/></svg>
                </button>
                <div id="dropdown-menu" class="hidden absolute right-0 mt-1 w-44 bg-white border border-gray-200 rounded-lg shadow-lg py-1 z-30 text-xs text-gray-700">
                    <button onclick="exportJSON(); toggleMenu();" class="w-full text-left px-4 py-2 hover:bg-gray-100 flex items-center gap-2">Export JSON</button>
                    <button onclick="document.getElementById('import-input').click(); toggleMenu();" class="w-full text-left px-4 py-2 hover:bg-gray-100 flex items-center gap-2">Import JSON</button>
                    <div class="border-t my-1"></div>
                    <button onclick="clearDatabase(); toggleMenu();" class="w-full text-left px-4 py-2 hover:bg-red-50 text-red-600 flex items-center gap-2">Clear database</button>
                </div>
            </div>
            <input type="file" id="import-input" accept=".json" class="hidden" onchange="importJSON(event)">
        </div>
    </div>

    <main class="flex-1 overflow-auto p-6 bg-white relative">
        <div id="tab-data" class="min-h-full">
            <div id="tree-root" class="mono text-xs space-y-1"></div>
        </div>

        <div id="tab-rules" class="hidden min-h-full flex flex-col">
            <div class="flex justify-between items-center mb-3">
                <div>
                    <h2 class="text-sm font-semibold text-gray-800">Security Rules</h2>
                    <p class="text-xs text-gray-500">Edit and publish rules directly to persistent storage.</p>
                </div>
                <div class="flex gap-2">
                    <button onclick="loadRules()" class="bg-gray-100 hover:bg-gray-200 border border-gray-300 text-gray-700 px-3 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5">
                        Discard
                    </button>
                    <button onclick="publishRules()" class="bg-blue-600 hover:bg-blue-700 text-white px-4 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5 shadow-xs">
                        Publish
                    </button>
                </div>
            </div>
            <textarea id="rules-editor" class="w-full flex-1 min-h-[500px] bg-gray-50 text-gray-800 font-mono text-xs p-4 rounded-md border border-gray-300 focus:outline-blue-500" spellcheck="false"></textarea>
        </div>

        <div id="tab-backups" class="hidden min-h-full space-y-4">
            <div class="flex justify-between items-center">
                <div>
                    <h2 class="text-sm font-semibold text-gray-800">Database Backups</h2>
                    <p class="text-xs text-gray-500">Create and manage snapshots of your database.</p>
                </div>
                <button onclick="createBackup()" class="bg-blue-600 hover:bg-blue-700 text-white px-3 py-1.5 rounded-md text-xs font-medium flex items-center gap-1.5 shadow-xs">
                    <svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 4v16m8-8H4"/></svg>
                    <span>Create</span>
                </button>
            </div>
            <div class="border border-gray-200 rounded-lg overflow-x-auto w-full">
                <table class="w-full text-left text-xs whitespace-nowrap min-w-max">
                    <thead class="bg-gray-50 border-b border-gray-200 text-gray-500 font-medium">
                        <tr>
                            <th class="px-4 py-2.5">Backup File</th>
                            <th class="px-4 py-2.5">Created Date</th>
                            <th class="px-4 py-2.5">Size</th>
                            <th class="px-4 py-2.5 text-right">Actions</th>
                        </tr>
                    </thead>
                    <tbody id="backups-list" class="divide-y divide-gray-200 text-gray-700"></tbody>
                </table>
            </div>
        </div>
    </main>

    <div id="node-modal" class="fixed inset-0 bg-black/40 hidden items-center justify-center p-4 z-50">
        <div class="bg-white rounded-lg shadow-xl w-full max-w-md p-5 border border-gray-200 text-gray-800">
            <h3 id="modal-heading" class="text-sm font-semibold mb-3 text-gray-900">Add Child Node</h3>
            <div class="space-y-3 text-xs">
                <div>
                    <label class="block text-gray-600 font-medium mb-1">Path</label>
                    <input id="input-path" type="text" readonly class="w-full bg-gray-100 border border-gray-300 rounded px-3 py-2 font-mono text-gray-600 text-xs">
                </div>
                <div id="field-key-container">
                    <label class="block text-gray-600 font-medium mb-1">Key</label>
                    <input id="input-key" type="text" placeholder="Key (e.g. name, user_id, profile)" class="w-full bg-white border border-gray-300 rounded px-3 py-2 font-mono text-gray-800 text-xs focus:outline-blue-500">
                </div>
                <div>
                    <label class="block text-gray-600 font-medium mb-1">Value</label>
                    <textarea id="input-val" rows="4" placeholder='Value (e.g. "Hello", 123, true, {"title": "Hello"} or {".sv": "timestamp"})' class="w-full bg-white border border-gray-300 rounded px-3 py-2 font-mono text-gray-800 text-xs focus:outline-blue-500"></textarea>
                </div>
            </div>
            <div class="flex justify-end gap-2 mt-5 text-xs font-medium">
                <button onclick="closeModal()" class="px-4 py-2 border border-gray-300 rounded hover:bg-gray-100 text-gray-700">Cancel</button>
                <button onclick="submitModal()" class="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded">Save</button>
            </div>
        </div>
    </div>

    <script>
        let db = {};
        let ws = null;
        let pingInterval = null;
        let reconnectTimer = null;
        let renderTimer = null;
        let modalMode = 'add';
        let expandedPaths = new Set();
        let retryCount = 0;
        document.getElementById('base-endpoint').innerText = window.location.origin + '/';
        const SVG_PLUS = `<svg class="w-3 h-3" fill="currentColor" viewBox="0 0 24 24"><path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z"/></svg>`;
        const SVG_EDIT = `<svg class="w-3 h-3" fill="currentColor" viewBox="0 0 24 24"><path d="M3 17.25V21h3.75L17.81 9.94l-3.75-3.75L3 17.25zM20.71 7.04c.39-.39.39-1.02 0-1.41l-2.34-2.34c-.39-.39-1.02-.39-1.41 0l-1.83 1.83 3.75 3.75 1.83-1.83z"/></svg>`;
        const SVG_TRASH = `<svg class="w-3 h-3 text-red-500" fill="currentColor" viewBox="0 0 24 24"><path d="M6 19c0 1.1.9 2 2 2h8c1.1 0 2-.9 2-2V7H6v12zM19 4h-3.5l-1-1h-5l-1 1H5v2h14V4z"/></svg>`;

        function scheduleRender() {
            if (renderTimer !== null) return;
            renderTimer = setTimeout(() => {
                renderTimer = null;
                requestAnimationFrame(renderTree);
            }, 150);
        }

        function toggleMenu() { document.getElementById('dropdown-menu').classList.toggle('hidden'); }
        window.onclick = function(e) {
            if (!e.target.closest('#dropdown-menu') && !e.target.closest('button[onclick*="toggleMenu"]')) {
                const m = document.getElementById('dropdown-menu');
                if (m) m.classList.add('hidden');
            }
        };

        function copyUrl() {
            const url = (document.getElementById('base-endpoint') && document.getElementById('base-endpoint').innerText.trim()) || (window.location.origin + '/');
            const btn = document.getElementById('copy-btn');
            function showSuccess() {
                if (btn) {
                    btn.innerHTML = `<svg class="w-3.5 h-3.5 text-green-600" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7"/></svg>`;
                    setTimeout(() => {
                        btn.innerHTML = `<svg class="w-3.5 h-3.5" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 16H6a2 2 0 01-2-2V6a2 2 0 012 2v2m-6 12h8a2 2 0 002-2v-8a2 2 0 00-2-2h-8a2 2 0 00-2 2v8a2 2 0 002 2z"></path></svg>`;
                    }, 1500);
                }
            }
            if (navigator.clipboard && navigator.clipboard.writeText) {
                navigator.clipboard.writeText(url).then(showSuccess).catch(() => fallbackCopy(url));
            } else {
                fallbackCopy(url);
            }
            function fallbackCopy(text) {
                try {
                    const ta = document.createElement('textarea');
                    ta.value = text;
                    ta.style.position = 'fixed';
                    ta.style.opacity = '0';
                    document.body.appendChild(ta);
                    ta.select();
                    document.execCommand('copy');
                    document.body.removeChild(ta);
                    showSuccess();
                } catch(e) {}
            }
        }

        function switchTab(tab) {
            ['data', 'rules', 'backups'].forEach(t => {
                document.getElementById(`tab-${t}`).classList.add('hidden');
                document.getElementById(`tab-${t}-btn`).className = 'pb-2 border-b-2 border-transparent text-gray-500 hover:text-gray-700';
            });
            document.getElementById(`tab-${tab}`).classList.remove('hidden');
            document.getElementById(`tab-${tab}-btn`).className = 'pb-2 border-b-2 border-blue-600 text-blue-600 font-medium';
            const toolbar = document.getElementById('data-toolbar');
            if (tab === 'data') toolbar.classList.remove('hidden');
            else toolbar.classList.add('hidden');
            if (tab === 'rules') loadRules();
            if (tab === 'backups') loadBackups();
        }

        async function loadRules() {
            try {
                const r = await fetch('/_admin/rules');
                const rules = await r.json();
                document.getElementById('rules-editor').value = JSON.stringify(rules, null, 2);
            } catch (e) {}
        }

        async function publishRules() {
            try {
                const text = document.getElementById('rules-editor').value;
                const parsed = JSON.parse(text);
                const res = await fetch('/_admin/rules', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(parsed) });
                if (res.ok) alert('Rules published successfully!');
                else alert('Failed to publish rules');
            } catch (e) { alert('Invalid JSON syntax: ' + e.message); }
        }

        async function loadBackups() {
            const res = await fetch('/_admin/backups');
            const list = await res.json();
            const tbody = document.getElementById('backups-list');
            tbody.innerHTML = '';
            if (list.length === 0) {
                tbody.innerHTML = '<tr><td colspan="4" class="px-4 py-4 text-center text-gray-400 italic">No backups found.</td></tr>';
                return;
            }
            list.forEach(b => {
                const tr = document.createElement('tr');
                const tdName = document.createElement('td');
                tdName.className = 'px-4 py-2.5 font-mono text-gray-900';
                tdName.textContent = b.filename;
                const tdDate = document.createElement('td');
                tdDate.className = 'px-4 py-2.5 text-gray-500';
                tdDate.textContent = b.date;
                const tdSize = document.createElement('td');
                tdSize.className = 'px-4 py-2.5 text-gray-500';
                tdSize.textContent = (b.size / 1024).toFixed(2) + ' KB';
                const tdAct = document.createElement('td');
                tdAct.className = 'px-4 py-2.5 text-right space-x-2';
                const rBtn = document.createElement('button');
                rBtn.className = 'text-blue-600 hover:underline';
                rBtn.textContent = 'Restore';
                rBtn.onclick = () => restoreBackup(b.filename);
                const dLink = document.createElement('a');
                dLink.className = 'text-gray-600 hover:underline';
                dLink.href = '/_admin/backups/download/' + encodeURIComponent(b.filename);
                dLink.textContent = 'Download';
                const delBtn = document.createElement('button');
                delBtn.className = 'text-red-600 hover:underline';
                delBtn.textContent = 'Delete';
                delBtn.onclick = () => deleteBackup(b.filename);
                tdAct.appendChild(rBtn);
                tdAct.appendChild(dLink);
                tdAct.appendChild(delBtn);
                tr.appendChild(tdName);
                tr.appendChild(tdDate);
                tr.appendChild(tdSize);
                tr.appendChild(tdAct);
                tbody.appendChild(tr);
            });
        }

        async function createBackup() {
            const res = await fetch('/_admin/backups', { method: 'POST' });
            if (res.ok) {
                loadBackups();
            } else {
                const err = await res.json().catch(() => ({}));
                alert('Failed to create backup: ' + (err.detail || 'Error'));
            }
        }

        async function restoreBackup(filename) {
            if (confirm(`Restore ${filename}? This will overwrite current database.`)) {
                const res = await fetch(`/_admin/backups/restore/${encodeURIComponent(filename)}`, { method: 'POST' });
                if (res.ok) {
                    refreshData();
                    alert('Backup restored successfully!');
                } else {
                    alert('Failed to restore backup');
                }
            }
        }

        async function deleteBackup(filename) {
            if (confirm(`Delete backup ${filename}?`)) {
                const res = await fetch(`/_admin/backups/${encodeURIComponent(filename)}`, { method: 'DELETE' });
                if (res.ok) {
                    loadBackups();
                } else {
                    alert('Failed to delete backup');
                }
            }
        }

        function applyLocalDelta(path, event, data) {
            const parts = path ? path.split('/').filter(Boolean) : [];
            if (event === 'delete' || data === null || data === undefined) {
                if (parts.length === 0) { db = {}; return; }
                let curr = db;
                for (let i = 0; i < parts.length - 1; i++) {
                    if (!curr || typeof curr !== 'object') return;
                    curr = curr[parts[i]];
                }
                if (curr && typeof curr === 'object') delete curr[parts[parts.length - 1]];
            } else if (event === 'put') {
                if (parts.length === 0) { db = data || {}; return; }
                let curr = db;
                for (let i = 0; i < parts.length - 1; i++) {
                    if (!curr[parts[i]] || typeof curr[parts[i]] !== 'object') curr[parts[i]] = {};
                    curr = curr[parts[i]];
                }
                curr[parts[parts.length - 1]] = data;
            } else if (event === 'patch' && data && typeof data === 'object') {
                Object.keys(data).forEach(k => {
                    const subPath = path ? `${path}/${k}` : k;
                    applyLocalDelta(subPath, data[k] === null ? 'delete' : 'put', data[k]);
                });
            }
        }

        function initWebSocket() {
            if (document.hidden) return;
            if (ws && ws.readyState <= 1) return;
            if (reconnectTimer) {
                clearTimeout(reconnectTimer);
                reconnectTimer = null;
            }
            const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
            const sock = new WebSocket(`${proto}//${window.location.host}/ws/?full=1`);
            ws = sock;
            sock.onopen = () => {
                retryCount = 0;
                if (pingInterval) clearInterval(pingInterval);
                pingInterval = setInterval(() => {
                    if (sock && sock.readyState === WebSocket.OPEN) {
                        sock.send(JSON.stringify({ type: 'ping' }));
                    }
                }, 25000);
            };
            sock.onmessage = (event) => {
                const msg = JSON.parse(event.data);
                if (msg.event === 'time' || msg.event === 'pong' || msg.event === 'ping' || msg.event === 'onDisconnectAck') return;
                if (msg.event === 'connected') {
                    if (!msg.notModified) {
                        db = msg.data || {};
                    }
                    renderTree();
                } else if (msg.event === 'snapshot') {
                    if (!msg.notModified) {
                        applyLocalDelta(msg.path || '', 'put', msg.data);
                        scheduleRender();
                    }
                } else {
                    applyLocalDelta(msg.path || '', msg.event, msg.data);
                    scheduleRender();
                }
            };
            sock.onclose = () => {
                if (pingInterval) clearInterval(pingInterval);
                if (sock !== ws) return;
                if (!document.hidden) {
                    const delay = Math.min(30000, 2000 * Math.pow(1.5, retryCount++));
                    reconnectTimer = setTimeout(initWebSocket, delay);
                }
            };
        }

        document.addEventListener("visibilitychange", () => {
            if (document.hidden) {
                if (ws) ws.close();
            } else {
                initWebSocket();
            }
        });

        async function refreshData() {
            try {
                const r = await fetch('/api-data');
                if (r.ok) {
                    const data = await r.json();
                    db = data || {};
                    scheduleRender();
                }
            } catch (e) {}
        }

        function renderTree() {
            const root = document.getElementById('tree-root');
            root.innerHTML = '';
            if (!db || Object.keys(db).length === 0) {
                root.innerHTML = '<div class="text-gray-400 italic py-6 text-center text-xs">Database is empty. Click "+ Add node" to begin.</div>';
                return;
            }
            const frag = document.createDocumentFragment();
            Object.keys(db).forEach(k => { frag.appendChild(createBranch(k, k, db[k])); });
            root.appendChild(frag);
        }

        function createBranch(path, key, val) {
            const isObj = typeof val === 'object' && val !== null && !Array.isArray(val);
            const isArr = Array.isArray(val);
            const isContainer = isObj || isArr;
            const container = document.createElement('div');
            container.className = 'my-0.5';
            const row = document.createElement('div');
            row.className = 'node-row group flex items-center py-1 px-2 rounded hover:bg-gray-100 transition cursor-pointer';
            const toggleWrap = document.createElement('span');
            toggleWrap.className = 'node-toggle';
            toggleWrap.innerText = isContainer ? '▸' : '';
            row.appendChild(toggleWrap);
            if (isContainer) {
                const dash = document.createElement('span');
                dash.className = 'node-dash';
                dash.innerText = '—';
                row.appendChild(dash);
            }
            if (key !== null) {
                const keyEl = document.createElement('span');
                keyEl.className = 'text-gray-800 mr-1.5';
                keyEl.innerText = key;
                row.appendChild(keyEl);
                if (!isContainer) {
                    const colon = document.createElement('span');
                    colon.className = 'text-gray-400 mr-2';
                    colon.innerText = ':';
                    row.appendChild(colon);
                }
            }
            if (!isContainer) {
                const valEl = document.createElement('span');
                if (typeof val === 'string') { valEl.className = 'text-green-700'; valEl.innerText = `"${val}"`; }
                else if (typeof val === 'number') { valEl.className = 'text-blue-600'; valEl.innerText = val; }
                else if (typeof val === 'boolean') { valEl.className = 'text-purple-600'; valEl.innerText = val; }
                else { valEl.className = 'text-gray-400'; valEl.innerText = 'null'; }
                row.appendChild(valEl);
            }
            const actions = document.createElement('div');
            actions.className = 'actions ml-4 items-center gap-1.5';
            if (isContainer) {
                const addBtn = document.createElement('button');
                addBtn.className = 'w-5 h-5 rounded hover:bg-gray-200 text-gray-600 flex items-center justify-center';
                addBtn.innerHTML = SVG_PLUS; addBtn.title = 'Add child node';
                addBtn.onclick = (e) => { e.stopPropagation(); openModal('add', path); };
                actions.appendChild(addBtn);
            } else {
                const editBtn = document.createElement('button');
                editBtn.className = 'w-5 h-5 rounded hover:bg-gray-200 text-gray-600 flex items-center justify-center';
                editBtn.innerHTML = SVG_EDIT; editBtn.title = 'Edit node';
                editBtn.onclick = (e) => { e.stopPropagation(); openModal('edit', path, val); };
                actions.appendChild(editBtn);
            }
            if (path !== '') {
                const delBtn = document.createElement('button');
                delBtn.className = 'w-5 h-5 rounded hover:bg-red-100 flex items-center justify-center';
                delBtn.innerHTML = SVG_TRASH; delBtn.title = 'Delete node';
                delBtn.onclick = (e) => { e.stopPropagation(); deleteNode(path); };
                actions.appendChild(delBtn);
            }
            row.appendChild(actions);
            container.appendChild(row);
            if (isContainer) {
                const childrenBox = document.createElement('div');
                childrenBox.className = 'pl-5 tree-line ml-2 space-y-0.5';
                const isOpen = expandedPaths.has(path);
                childrenBox.style.display = isOpen ? 'block' : 'none';
                toggleWrap.classList.toggle('open', isOpen);
                const keys = isObj ? Object.keys(val) : val.map((_, i) => i);
                keys.forEach(k => {
                    const subPath = path ? `${path}/${k}` : `${k}`;
                    childrenBox.appendChild(createBranch(subPath, k, val[k]));
                });
                container.appendChild(childrenBox);
                row.onclick = () => {
                    const willOpen = childrenBox.style.display === 'none';
                    childrenBox.style.display = willOpen ? 'block' : 'none';
                    toggleWrap.classList.toggle('open', willOpen);
                    if (willOpen) expandedPaths.add(path); else expandedPaths.delete(path);
                };
            }
            return container;
        }

        function openModal(mode, path, currentVal = '') {
            modalMode = mode;
            document.getElementById('input-path').value = path ? `/${path}` : '/';
            const keyGroup = document.getElementById('field-key-container');
            if (mode === 'add') {
                document.getElementById('modal-heading').innerText = 'Add Child Node';
                keyGroup.style.display = 'block';
                document.getElementById('input-key').value = '';
                document.getElementById('input-val').value = '';
            } else {
                document.getElementById('modal-heading').innerText = 'Edit Value';
                keyGroup.style.display = 'none';
                document.getElementById('input-val').value = JSON.stringify(currentVal);
            }
            document.getElementById('node-modal').classList.remove('hidden');
            document.getElementById('node-modal').classList.add('flex');
        }

        function closeModal() {
            document.getElementById('node-modal').classList.add('hidden');
            document.getElementById('node-modal').classList.remove('flex');
        }

        async function submitModal() {
            const rawPath = document.getElementById('input-path').value.replace(/^\\//, '');
            const rawVal = document.getElementById('input-val').value.trim();
            let parsed;
            if (rawVal === '') {
                parsed = "";
            } else {
                try {
                    parsed = JSON.parse(rawVal);
                } catch (e) {
                    parsed = rawVal;
                }
            }
            let target = rawPath;
            if (modalMode === 'add') {
                const key = document.getElementById('input-key').value.trim();
                if (!key) return alert('Key name is required');
                target = rawPath ? `${rawPath}/${key}` : key;
            }
            if (modalMode === 'add' && rawPath) expandedPaths.add(rawPath);
            const targetPath = target ? `/${target}.json` : '/.json';
            const res = await fetch(targetPath, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(parsed) });
            if (!res.ok) { const err = await res.json(); alert('Action Denied: ' + (err.detail || 'Error')); }
            else { closeModal(); }
        }

        async function deleteNode(path) {
            if (confirm(`Delete node "/${path}"?`)) {
                expandedPaths.delete(path);
                const res = await fetch(`/${path}.json`, { method: 'DELETE' });
                if (!res.ok) {
                    const err = await res.json().catch(() => ({}));
                    alert('Delete failed: ' + (err.detail || 'Permission denied'));
                }
            }
        }

        function exportJSON() {
            const dataStr = "data:text/json;charset=utf-8," + encodeURIComponent(JSON.stringify(db, null, 2));
            const a = document.createElement('a'); a.href = dataStr; a.download = "database_export.json";
            document.body.appendChild(a); a.click(); a.remove();
        }

        function importJSON(event) {
            const file = event.target.files[0]; if (!file) return;
            const reader = new FileReader();
            reader.onload = async function(e) {
                try {
                    const parsed = JSON.parse(e.target.result);
                    if (confirm('Importing this JSON will overwrite the database. Continue?')) {
                        const res = await fetch('/.json', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(parsed) });
                        if (res.ok) { refreshData(); }
                    }
                } catch (err) { alert('Invalid JSON file: ' + err.message); }
            };
            reader.readAsText(file); event.target.value = '';
        }

        async function clearDatabase() {
            if (confirm('Clear entire database? This cannot be undone.')) {
                const res = await fetch('/.json', { method: 'DELETE' });
                if (!res.ok) {
                    alert('Failed to clear database: Permission denied');
                }
            }
        }
        initWebSocket();
    </script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
async def serve_dashboard():
    return HTML_CONSOLE


@app.get("/uploads/{filename:path}")
async def serve_upload_file(filename: str):
    clean_name = os.path.basename(filename)
    ext = os.path.splitext(clean_name)[1].lower()
    fpath = os.path.join(UPLOADS_DIR, clean_name)

    headers = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "X-Content-Type-Options": "nosniff",
    }
    if ext in ATTACHMENT_EXTS:
        headers["Content-Disposition"] = f'attachment; filename="{clean_name}"'

    if os.path.isfile(fpath):
        return FileResponse(fpath, headers=headers)

    fs = get_hf_fs()
    if fs:
        remote_path = f"hf://buckets/{BUCKET_NAME}/uploads/{clean_name}"
        exists = await asyncio.to_thread(fs.exists, remote_path)
        if exists:
            content_type, _ = mimetypes.guess_type(clean_name)
            content_type = content_type or "application/octet-stream"

            def _iter_remote():
                with fs.open(remote_path, "rb") as rf:
                    while chunk := rf.read(256 * 1024):
                        yield chunk

            return StreamingResponse(_iter_remote(), media_type=content_type, headers=headers)

    raise HTTPException(status_code=404, detail="File not found")


@app.delete("/uploads/{filename:path}")
async def delete_upload_file(filename: str, request: Request):
    auth = resolve_auth(request)
    if filename.endswith(".json"):
        return await delete_endpoint(f"uploads/{filename}", request)

    clean_name = os.path.basename(filename)
    if not clean_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid filename")

    deleted_paths: List[str] = []
    affected: List[List[str]] = []
    async with db_lock:
        matched_paths = find_file_record_paths(DATABASE, clean_name)
        paths_to_check = matched_paths if matched_paths else [["uploads", os.path.splitext(clean_name)[0]]]

        for p_parts in paths_to_check:
            if not check_write_permission(p_parts, None, auth, is_patch=False):
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied")

        for p_parts in matched_paths:
            if delete_nested(DATABASE, p_parts):
                invalidate_cache(p_parts)
                deleted_paths.append("/".join(p_parts))
                affected.append(p_parts)

        if deleted_paths:
            invalidate_cache([])
            await save_db(affected)

    for p in deleted_paths:
        await broadcast(p, None, "delete")

    fpath = os.path.join(UPLOADS_DIR, clean_name)
    _cleanup_files_bg([fpath], [f"uploads/{clean_name}"])

    return {"status": "deleted", "filename": clean_name}


@app.post("/api/upload")
async def upload_media_file(
    request: Request,
    file: UploadFile = File(...),
    target_path: str = Form("uploads"),
):
    auth = resolve_auth(request)
    push_id = generate_push_id()
    original_name = file.filename or "file"
    _, ext = os.path.splitext(original_name)
    saved_filename = f"{push_id}{ext}"
    dest_path = os.path.join(UPLOADS_DIR, saved_filename)
    path_parts = [p for p in target_path.strip("/").split("/") if p] + [push_id]

    async with db_lock:
        if _can_pre_reject_upload(path_parts, auth):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied")

    size = 0
    buffer = None
    try:
        buffer = open(dest_path, "wb")
        while chunk := await file.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD_SIZE:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="File too large (max 50MB)",
                )
            await asyncio.to_thread(buffer.write, chunk)
    except Exception as e:
        if buffer is not None:
            buffer.close()
            buffer = None
        _cleanup_files_bg([dest_path], [])
        if isinstance(e, HTTPException):
            raise e
        raise HTTPException(status_code=500, detail=f"Failed to write file: {str(e)}")
    finally:
        if buffer is not None:
            buffer.close()

    is_hf_configured = bool(HF_TOKEN and not HF_TOKEN.startswith("hf_YOUR"))
    if is_hf_configured:
        file_url = f"https://huggingface.co/buckets/{BUCKET_NAME}/resolve/uploads/{saved_filename}"
    else:
        base_url = str(request.base_url).rstrip("/")
        file_url = f"{base_url}/uploads/{saved_filename}"

    record = normalize_firebase_data({
        "id": push_id,
        "name": original_name,
        "filename": saved_filename,
        "url": file_url,
        "content_type": file.content_type,
        "size": size,
        "timestamp": server_now_ms(),
    })

    async with db_lock:
        new_root = _build_post_write_root(path_parts, record, is_patch=False)
        if not check_write_permission(path_parts, record, auth, new_root_val=new_root):
            _cleanup_files_bg([dest_path], [])
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied")
        if not check_validation(path_parts, record, auth, new_root_val=new_root):
            _cleanup_files_bg([dest_path], [])
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Validation failed")

    if is_hf_configured:
        pushed = await push_single_file_to_hf(dest_path, f"uploads/{saved_filename}")
        _cleanup_files_bg([dest_path], [])
        if not pushed:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Cloud storage push failed. Please try again.",
            )

    clean_path = "/".join(path_parts)
    broadcast_record = None
    async with db_lock:
        new_root = _build_post_write_root(path_parts, record, is_patch=False)
        if not check_write_permission(path_parts, record, auth, new_root_val=new_root) or not check_validation(
            path_parts, record, auth, new_root_val=new_root
        ):
            _cleanup_files_bg(
                [dest_path] if not is_hf_configured else [],
                [f"uploads/{saved_filename}"] if is_hf_configured else [],
            )
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission or validation failed")

        set_nested_clean(DATABASE, path_parts, record)
        invalidate_cache(path_parts)
        await save_db([path_parts])
        if has_any_subscribers():
            broadcast_record = fast_clone(record)

    if broadcast_record is not None:
        await broadcast(clean_path, broadcast_record, "put")
    return jresp({"status": "success", "path": clean_path, "data": record})


@app.get("/api-data")
@app.get("/api-data/")
@app.get("/api-data/{full_path:path}")
async def get_raw_data(request: Request, full_path: str = ""):
    auth = resolve_auth(request)
    path_parts = [p for p in full_path.strip("/").split("/") if p]
    headers = {}
    async with db_lock:
        if not check_read_permission(path_parts, auth):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied")
        data = DATABASE if not path_parts else get_nested(DATABASE, path_parts)
        if data is None:
            data = {}
        if wants_etag(request):
            etag = generate_etag(data)
            headers["ETag"] = etag
            if_none_match = request.headers.get("if-none-match")
            if if_none_match and if_none_match == etag:
                return Response(status_code=304, headers=headers)
        body_bytes = dumps_bytes(data)

    return Response(content=body_bytes, status_code=200, media_type="application/json", headers=headers)


@app.get("/_admin/rules")
async def get_rules():
    load_rules()
    return jresp(RULES)


@app.post("/_admin/rules")
async def update_rules(new_rules: Dict[str, Any] = Body(...)):
    global RULES
    RULES = new_rules
    await save_rules_file()
    return jresp({"status": "success", "rules": RULES})


@app.get("/_admin/backups")
async def list_backups():
    files_map = {}
    if os.path.isdir(BACKUPS_DIR):
        for f in os.listdir(BACKUPS_DIR):
            if f.endswith(".json"):
                fp = os.path.join(BACKUPS_DIR, f)
                stat = os.stat(fp)
                files_map[f] = {
                    "filename": f,
                    "date": datetime.fromtimestamp(stat.st_mtime, timezone.utc).strftime("%b %d, %Y %I:%M %p"),
                    "size": stat.st_size,
                }

    def _fetch_remote():
        fs = get_hf_fs()
        if not fs:
            return []
        remote_backups = f"hf://buckets/{BUCKET_NAME}/backups"
        try:
            if fs.exists(remote_backups):
                items = fs.ls(remote_backups, detail=True)
                res = []
                for it in items:
                    name = os.path.basename(it.get("name", ""))
                    if name.endswith(".json"):
                        size = it.get("size", 0)
                        mtime = it.get("last_modified")
                        if isinstance(mtime, datetime):
                            d_str = mtime.strftime("%b %d, %Y %I:%M %p")
                        else:
                            d_str = datetime.now(timezone.utc).strftime("%b %d, %Y %I:%M %p")
                        res.append({"filename": name, "date": d_str, "size": size})
                return res
        except Exception:
            pass
        return []

    remote_items = await asyncio.to_thread(_fetch_remote)
    for item in remote_items:
        if item["filename"] not in files_map:
            files_map[item["filename"]] = item

    return sorted(list(files_map.values()), key=lambda x: x["filename"], reverse=True)


@app.post("/_admin/backups")
async def make_backup():
    filename = f"backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.json"
    dest = _safe_backup_path(filename)
    async with db_lock:
        snapshot_bytes = dumps_bytes(_persistent_view(DATABASE))
    await asyncio.to_thread(_atomic_write_bytes, dest, snapshot_bytes)
    await push_single_file_to_hf(dest, f"backups/{filename}")
    return {"status": "created", "filename": filename}


@app.post("/_admin/backups/restore/{filename}")
async def restore_backup(filename: str):
    src = _safe_backup_path(filename)
    if not os.path.exists(src):
        def _fetch_backup():
            fs = get_hf_fs()
            if fs:
                remote_path = f"hf://buckets/{BUCKET_NAME}/backups/{os.path.basename(filename)}"
                try:
                    if fs.exists(remote_path):
                        fs.get_file(remote_path, src)
                except Exception:
                    pass
        await asyncio.to_thread(_fetch_backup)

    if not os.path.exists(src):
        raise HTTPException(status_code=404, detail="Backup file not found")

    def _read():
        with open(src, "rb") as f:
            raw = f.read()
            return orjson.loads(raw) if orjson is not None else json.loads(raw.decode("utf-8", "replace"))

    data = normalize_firebase_data(await asyncio.to_thread(_read))
    broadcast_snapshot = None
    async with db_lock:
        DATABASE.clear()
        if isinstance(data, dict):
            DATABASE.update(data)
        invalidate_cache([])
        await save_db()
        if has_any_subscribers():
            broadcast_snapshot = fast_clone(DATABASE)
    await flush_now()
    if broadcast_snapshot is not None:
        await broadcast("", broadcast_snapshot, "put")
    return {"status": "restored"}


@app.get("/_admin/backups/download/{filename}")
async def download_backup(filename: str):
    fp = _safe_backup_path(filename)
    if not os.path.exists(fp):
        def _fetch_backup():
            fs = get_hf_fs()
            if fs:
                remote_path = f"hf://buckets/{BUCKET_NAME}/backups/{os.path.basename(filename)}"
                try:
                    if fs.exists(remote_path):
                        fs.get_file(remote_path, fp)
                except Exception:
                    pass
        await asyncio.to_thread(_fetch_backup)

    if not os.path.exists(fp):
        raise HTTPException(status_code=404, detail="Backup file not found")
    return FileResponse(fp, media_type="application/json", filename=os.path.basename(fp))


@app.delete("/_admin/backups/{filename}")
async def delete_backup(filename: str):
    fp = _safe_backup_path(filename)
    _cleanup_files_bg([fp], [f"backups/{os.path.basename(filename)}"])
    return {"status": "deleted"}


@app.get("/api/time")
async def get_server_time(clientTime: Optional[int] = Query(None)):
    now_ms = server_now_ms()
    offset = (now_ms - clientTime) if clientTime is not None else 0
    return JSONResponse(
        {
            "serverTime": now_ms,
            "serverTimeOffset": offset,
            "iso": datetime.fromtimestamp(now_ms / 1000, timezone.utc).isoformat(),
        },
        headers=NO_STORE_HEADERS,
    )


@app.get("/.info/{info_path:path}")
async def info_endpoint(info_path: str, clientTime: Optional[int] = Query(None)):
    key = strip_json_suffix(info_path).strip("/")
    now_ms = server_now_ms()
    if key == "serverTime":
        return JSONResponse(now_ms, headers=NO_STORE_HEADERS)
    if key == "serverTimeOffset":
        offset = (now_ms - clientTime) if clientTime is not None else 0
        return JSONResponse(offset, headers=NO_STORE_HEADERS)
    if key == "connected":
        return JSONResponse(True, headers=NO_STORE_HEADERS)
    raise HTTPException(status_code=404, detail="Unknown info path")


@app.get("/{full_path:path}")
async def read_endpoint(
    full_path: str,
    request: Request,
    shallow: bool = False,
    orderBy: Optional[str] = Query(None),
    equalTo: Optional[str] = Query(None),
    startAt: Optional[str] = Query(None),
    endAt: Optional[str] = Query(None),
    limitToFirst: Optional[int] = Query(None),
    limitToLast: Optional[int] = Query(None),
):
    auth = resolve_auth(request)
    full_path = strip_json_suffix(full_path)
    path_parts = [p for p in full_path.strip("/").split("/") if p]
    headers = {}

    async with db_lock:
        if not check_read_permission(path_parts, auth):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Permission denied")
        data = DATABASE if not path_parts else get_nested(DATABASE, path_parts)

        if wants_etag(request):
            etag = generate_etag(data)
            headers["ETag"] = etag
            if_none_match = request.headers.get("if-none-match")
            if if_none_match and if_none_match == etag:
                return Response(status_code=304, headers=headers)

        if data is None:
            body_bytes = b"null"
        elif shallow and isinstance(data, dict):
            body_bytes = dumps_bytes({k: True for k in data.keys()})
        elif orderBy and isinstance(data, dict):
            clean_order_by = orderBy.strip('"\'')
            path_key = "/".join(path_parts)
            idx_cfg = get_index_configuration(path_parts)
            is_indexed = (isinstance(idx_cfg, list) and clean_order_by in idx_cfg) or (
                isinstance(idx_cfg, str) and clean_order_by == idx_cfg
            )
            q_dict = {
                "orderBy": clean_order_by,
                "equalTo": equalTo,
                "startAt": startAt,
                "endAt": endAt,
                "limitToFirst": limitToFirst,
                "limitToLast": limitToLast,
            }
            filtered = _limit_snapshot_locked(data, q_dict, path_key=path_key, use_cache=is_indexed)
            body_bytes = dumps_bytes(filtered)
        else:
            body_bytes = dumps_bytes(data)

    return Response(content=body_bytes, status_code=200, media_type="application/json", headers=headers)


@app.put("/{full_path:path}")
@app.put("/")
async def write_endpoint(request: Request, full_path: str = "", payload: Any = Body(None)):
    auth = resolve_auth(request)
    full_path = strip_json_suffix(full_path)
    path_parts = [p for p in full_path.strip("/").split("/") if p]
    res = await apply_mutation(
        action="put",
        path_parts=path_parts,
        payload=payload,
        auth=auth,
        if_match=request.headers.get("if-match"),
        include_etag=wants_etag(request),
    )
    if not res["ok"]:
        raise HTTPException(status_code=res["status_code"], detail=res["error"])
    headers = {"ETag": res["etag"]} if "etag" in res else None
    return jresp(res.get("data"), headers=headers)


@app.patch("/{full_path:path}")
async def patch_endpoint(full_path: str, request: Request, payload: Dict[str, Any] = Body(...)):
    auth = resolve_auth(request)
    full_path = strip_json_suffix(full_path)
    base_parts = [p for p in full_path.strip("/").split("/") if p]
    res = await apply_mutation(
        action="patch",
        path_parts=base_parts,
        payload=payload,
        auth=auth,
        if_match=request.headers.get("if-match"),
    )
    if not res["ok"]:
        raise HTTPException(status_code=res["status_code"], detail=res["error"])
    return jresp(res.get("data", {}))


@app.post("/{full_path:path}")
async def post_push_endpoint(full_path: str, request: Request, payload: Any = Body(None)):
    auth = resolve_auth(request)
    full_path = strip_json_suffix(full_path)
    path_parts = [p for p in full_path.strip("/").split("/") if p]
    res = await apply_mutation(
        action="push",
        path_parts=path_parts,
        payload=payload,
        auth=auth,
    )
    if not res["ok"]:
        raise HTTPException(status_code=res["status_code"], detail=res["error"])
    return jresp({"name": res["name"]})


@app.delete("/{full_path:path}")
@app.delete("/")
async def delete_endpoint(full_path: str = "", request: Request = None):
    auth = resolve_auth(request) if request is not None else None
    full_path = strip_json_suffix(full_path)
    path_parts = [p for p in full_path.strip("/").split("/") if p]
    if_match = request.headers.get("if-match") if request is not None else None
    res = await apply_mutation(
        action="delete",
        path_parts=path_parts,
        auth=auth,
        if_match=if_match,
    )
    if not res["ok"]:
        raise HTTPException(status_code=res["status_code"], detail=res["error"])
    return jresp({"status": "deleted", "path": res["path"]})


@app.websocket("/ws/{full_path:path}")
@app.websocket("/ws/")
async def ws_endpoint(websocket: WebSocket, full_path: str = ""):
    auth = resolve_auth_ws(websocket)
    path_parts = [p for p in full_path.strip("/").split("/") if p]
    async with db_lock:
        allowed = check_read_permission(path_parts, auth)
    if not allowed:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await websocket.accept()
    active_websockets.add(websocket)
    ws_disconnect_ops[websocket] = {}

    wq: asyncio.Queue = asyncio.Queue(maxsize=WS_QUEUE_MAX)
    ws_queues[websocket] = wq
    writer_task = asyncio.create_task(_ws_writer(websocket, wq))

    clean_path = "/".join(path_parts)
    qp = websocket.query_params
    q_params = {
        k: qp.get(k)
        for k in ("orderBy", "limitToFirst", "limitToLast", "startAt", "endAt", "equalTo")
        if qp.get(k) is not None
    }
    wants_full = qp.get("full") in ("1", "true")

    if path_parts or wants_full:
        sub_add(clean_path, websocket, q_params or None)
        async with db_lock:
            raw_data = get_nested(DATABASE, path_parts) if path_parts else DATABASE
            snap_data = _limit_snapshot_locked(raw_data, q_params, clean_path, use_cache=bool(q_params))
            msg: Dict[str, Any] = {"event": "connected", "path": clean_path, "serverTime": server_now_ms()}
            if path_parts:
                et = generate_etag(snap_data)
                msg["etag"] = et
                client_etag = qp.get("etag") or qp.get("hash")
                if client_etag and client_etag.strip('"') == et.strip('"'):
                    msg["notModified"] = True
            if not msg.get("notModified"):
                msg["data"] = snap_data
            init_payload = dumps_str(msg)
        _send_ws_safe(websocket, init_payload)
    else:
        _send_ws_safe(
            websocket,
            dumps_str({"event": "connected", "path": "", "serverTime": server_now_ms()}),
        )

    try:
        while True:
            try:
                raw_msg = await asyncio.wait_for(websocket.receive_text(), timeout=45.0)
            except asyncio.TimeoutError:
                ping_ok = _send_ws_safe(
                    websocket, dumps_str({"event": "ping", "serverTime": server_now_ms()})
                )
                if not ping_ok:
                    break
                continue

            try:
                msg = json.loads(raw_msg)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue

            msg_type = msg.get("type") or msg.get("action")
            if msg_type == "ping":
                _send_ws_safe(websocket, dumps_str({"event": "pong", "serverTime": server_now_ms()}))

            elif msg_type == "time":
                now_ms = server_now_ms()
                client_time = msg.get("clientTime")
                offset = (now_ms - client_time) if _is_number(client_time) else 0
                _send_ws_safe(
                    websocket,
                    dumps_str({"event": "time", "serverTime": now_ms, "serverTimeOffset": offset}),
                )

            elif msg_type == "auth":
                token = msg.get("token") or msg.get("cred")
                new_auth = _resolve_auth_from_token(token)
                if token and not new_auth:
                    _send_ws_safe(
                        websocket,
                        dumps_str({"event": "authAck", "status": "error", "message": "Invalid token"}),
                    )
                else:
                    auth = new_auth
                    revoked: List[str] = []
                    current_paths = list(ws_subs.get(websocket, ()))
                    if current_paths:
                        async with db_lock:
                            for sp in current_paths:
                                sp_parts = [p for p in sp.split("/") if p] if sp else []
                                if not check_read_permission(sp_parts, auth):
                                    revoked.append(sp)
                    for sp in revoked:
                        sub_remove(sp, websocket)
                        _send_ws_safe(
                            websocket,
                            dumps_str({"event": "error", "path": sp, "message": "Permission denied"}),
                        )
                    _send_ws_safe(
                        websocket,
                        dumps_str({"event": "authAck", "status": "ok", "uid": auth.uid if auth else None}),
                    )

            elif msg_type in ("subscribe", "listen", "q"):
                target_path = strip_json_suffix(str(msg.get("path", ""))).strip("/")
                t_parts = [p for p in target_path.split("/") if p]
                raw_q = msg.get("query") if isinstance(msg.get("query"), dict) else msg
                q_spec = {
                    k: raw_q.get(k)
                    for k in ("orderBy", "limitToFirst", "limitToLast", "startAt", "endAt", "equalTo")
                    if raw_q.get(k) is not None
                } or None

                out_payload = None
                async with db_lock:
                    if check_read_permission(t_parts, auth):
                        raw_data = get_nested(DATABASE, t_parts) if t_parts else DATABASE
                        snap_data = _limit_snapshot_locked(raw_data, q_spec, target_path, use_cache=bool(q_spec))
                        out: Dict[str, Any] = {"event": "snapshot", "path": target_path, "serverTime": server_now_ms()}
                        et = generate_etag(snap_data)
                        out["etag"] = et
                        client_hash = msg.get("hash") or msg.get("etag")
                        if client_hash and str(client_hash).strip('"') == et.strip('"'):
                            out["notModified"] = True
                        if not out.get("notModified"):
                            out["data"] = snap_data
                        out_payload = dumps_str(out)
                        sub_add(target_path, websocket, q_spec)
                if out_payload is None:
                    _send_ws_safe(
                        websocket,
                        dumps_str({"event": "error", "path": target_path, "message": "Permission denied"}),
                    )
                else:
                    _send_ws_safe(websocket, out_payload)

            elif msg_type in ("unsubscribe", "unlisten", "n"):
                target_path = strip_json_suffix(str(msg.get("path", ""))).strip("/")
                sub_remove(target_path, websocket)

            elif msg_type in ("set", "put", "update", "patch", "push", "remove", "delete"):
                raw_target = strip_json_suffix(str(msg.get("path", ""))).strip("/")
                req_id = msg.get("reqId") or msg.get("r")
                t_parts = [p for p in raw_target.split("/") if p]
                val = msg.get("data")

                if msg_type == "push":
                    action = "push"
                elif msg_type in ("update", "patch"):
                    action = "patch"
                elif msg_type in ("set", "put"):
                    action = "put"
                else:
                    action = "delete"

                try:
                    res = await apply_mutation(
                        action=action,
                        path_parts=t_parts,
                        payload=val,
                        auth=auth,
                    )
                    if not res["ok"]:
                        ack = {"event": "writeAck", "reqId": req_id, "status": "error", "error": res["error"]}
                    else:
                        ack = {"event": "writeAck", "reqId": req_id, "path": res["path"], "status": "ok"}
                        if "name" in res:
                            ack["name"] = res["name"]
                    _send_ws_safe(websocket, dumps_str(ack))
                except Exception as e:
                    _send_ws_safe(
                        websocket,
                        dumps_str({"event": "writeAck", "reqId": req_id, "status": "error", "error": str(e)}),
                    )

            elif msg_type in ("onDisconnectPut", "onDisconnectPatch", "onDisconnectDelete", "onDisconnectCancel"):
                raw_target = msg.get("path")
                if raw_target is None:
                    target_clean = clean_path
                else:
                    rel_clean = strip_json_suffix(str(raw_target)).strip("/")
                    if str(raw_target).startswith("/"):
                        target_clean = rel_clean
                    else:
                        target_clean = f"{clean_path}/{rel_clean}".strip("/") if clean_path else rel_clean

                ops = ws_disconnect_ops.setdefault(websocket, {})
                if msg_type == "onDisconnectCancel":
                    ops.pop(target_clean, None)
                elif msg_type == "onDisconnectPut":
                    ops[target_clean] = ("put", msg.get("data"))
                elif msg_type == "onDisconnectPatch":
                    if isinstance(msg.get("data"), dict):
                        ops[target_clean] = ("patch", msg.get("data"))
                elif msg_type == "onDisconnectDelete":
                    ops[target_clean] = ("delete", None)

                _send_ws_safe(
                    websocket,
                    dumps_str({"event": "onDisconnectAck", "type": msg_type, "path": target_clean}),
                )
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        if ws_queues.get(websocket) is wq:
            ws_queues.pop(websocket, None)
        writer_task.cancel()
        _drop_ws(websocket)
        pending_ops = ws_disconnect_ops.pop(websocket, {})
        if pending_ops:
            try:
                await execute_disconnect_ops(pending_ops, auth)
            except Exception:
                pass


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PORT", 8000))
    ws_deflate = os.getenv("WS_PER_MESSAGE_DEFLATE", "true").lower() in ("1", "true", "yes")
    uvicorn.run("app:app", host="0.0.0.0", port=port, ws_per_message_deflate=ws_deflate)
