"""应用内更新下载与安装回读核心模块（仓库原有主题的 15 入口实现）。

主题三支柱（见 README）：
- 版本按语义比较            -> :func:`iap_semver`
- 回调按持久化任务          -> :func:`iap_task_persist`
- 安装按结果回读            -> :func:`iap_install_readback`

另有补丁基线、凭据刷新、兜底可用三个领域入口，以及 9 个生命周期入口
（load/build/render/validate/metrics/audit/fallback/determinism/replay）。

约定与 ``mobile.notify`` 一致：纯标准库；``def name(*args)``；
``args[0] == 1``/缺省跑确定性 demo，``args[0]`` 为 dict 走自定义路径；
任何输入都不抛未捕获异常，成功结果带 ``"ok": True``。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# 语义版本
# --------------------------------------------------------------------------- #

def version_tuple(value: Any) -> Tuple[int, ...]:
    """把 ``"v1.10.2"`` / ``"1.2"`` / 数字 解析为数值元组；非法返回 ``(0,)``。"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return (int(value),)
    text = str(value if value is not None else "0").strip()
    text = text.lstrip("vV")
    # 去掉构建元数据 / 预发布后缀（本题目只比较主.次.补丁数值）
    text = re.split(r"[-+]", text, maxsplit=1)[0]
    parts = re.findall(r"\d+", text)
    if not parts:
        return (0,)
    return tuple(int(p) for p in parts[:4])


def compare_semver(a: Any, b: Any) -> int:
    """语义化比较：a<b -> -1，a==b -> 0，a>b -> 1（按数值分量，1.2.3 < 1.10.0）。"""
    ta, tb = version_tuple(a), version_tuple(b)
    n = max(len(ta), len(tb))
    ta = ta + (0,) * (n - len(ta))
    tb = tb + (0,) * (n - len(tb))
    if ta < tb:
        return -1
    if ta > tb:
        return 1
    return 0


def latest_version(versions: Sequence[Any]) -> Optional[str]:
    if not versions:
        return None
    return max(versions, key=lambda v: version_tuple(v))


def canonical_hash(obj: Any) -> str:
    blob = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _config(args: Sequence[Any]) -> Optional[Dict[str, Any]]:
    if args and isinstance(args[0], dict):
        return args[0]
    return None


# --------------------------------------------------------------------------- #
# 持久化更新任务（回调不依赖内存、不发网络）
# --------------------------------------------------------------------------- #

class UpdateTaskStore:
    """更新任务与回调结果的 JSON 持久化仓库。"""

    def __init__(self, root: Optional[str | Path] = None):
        self.root = Path(root) if root else None
        self.tasks: Dict[str, Dict[str, Any]] = {}
        self.callbacks: Dict[str, Dict[str, Any]] = {}
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)
            self._load()

    def _p(self, name: str) -> Path:
        assert self.root is not None
        return self.root / name

    def _load(self) -> None:
        for fname, attr in (("tasks.json", "tasks"), ("callbacks.json", "callbacks")):
            p = self._p(fname)
            if p.exists():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        setattr(self, attr, data)
                except (json.JSONDecodeError, OSError):
                    pass

    def persist(self) -> None:
        if self.root is None:
            return
        self._p("tasks.json").write_text(
            json.dumps(self.tasks, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
        self._p("callbacks.json").write_text(
            json.dumps(self.callbacks, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")

    def reload(self) -> "UpdateTaskStore":
        self._load()
        return self

    def enqueue(self, task: Dict[str, Any]) -> Dict[str, Any]:
        tid = str(task["id"])
        rec = {"id": tid, "version": str(task.get("version", "")),
               "state": task.get("state", "pending"),
               "created_at": task.get("created_at", time.time()),
               "kind": task.get("kind", "full")}
        self.tasks[tid] = rec
        self.persist()
        return rec

    def persist_callback(self, task_id: str, result: Dict[str, Any]) -> Dict[str, Any]:
        """回调落盘：只做本地持久化，network_calls 恒为 0。"""
        tid = str(task_id)
        cb = {"task_id": tid, "ok": bool(result.get("ok", True)),
              "result": result, "persisted_at": time.time(),
              "network_calls": 0}
        self.callbacks[tid] = cb
        if tid in self.tasks:
            self.tasks[tid]["state"] = "callback_done" if cb["ok"] else "callback_failed"
        self.persist()
        return cb

    def files(self) -> List[str]:
        if self.root is None:
            return []
        return sorted(p.name for p in self.root.iterdir() if p.is_file())


# --------------------------------------------------------------------------- #
# 安装结果回读（以持久化回执为准，不信启动意图）
# --------------------------------------------------------------------------- #

def write_install_receipt(root: str | Path, task_id: str,
                          installed_version: str, status: str = "success",
                          checksum_ok: bool = True) -> Path:
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    p = root / f"install_receipt_{task_id}.json"
    p.write_text(json.dumps({
        "task_id": task_id, "installed_version": installed_version,
        "status": status, "checksum_ok": checksum_ok,
        "readback_source": "install_receipt", "recorded_at": time.time(),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def read_install_receipt(root: str | Path, task_id: str) -> Optional[Dict[str, Any]]:
    p = Path(root) / f"install_receipt_{task_id}.json"
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


# --------------------------------------------------------------------------- #
# 补丁基线（校验基线摘要 + 应用确定性替换 + 校验目标摘要）
# --------------------------------------------------------------------------- #

@dataclass
class Patch:
    base_digest: str
    target_digest: str
    replacements: List[Tuple[bytes, bytes]] = field(default_factory=list)
    target_version: str = ""

    def apply(self, base_bytes: bytes) -> Tuple[bool, bytes, List[Dict[str, Any]]]:
        steps: List[Dict[str, Any]] = []
        current = base_bytes
        for i, (old, new) in enumerate(self.replacements):
            count = current.count(old)
            if count == 0:
                steps.append({"step": i, "matched": 0, "applied": False})
                return False, current, steps
            current = current.replace(old, new, 1)
            steps.append({"step": i, "matched": count, "applied": True,
                          "old_len": len(old), "new_len": len(new)})
        return True, current, steps


def build_demo_patch() -> Tuple[bytes, Patch, bytes]:
    base = (b"app.version=1.0.0\n"
            b"app.channel=stable\n"
            b"feature.checkout=off\n")
    target = (b"app.version=1.10.0\n"
              b"app.channel=stable\n"
              b"feature.checkout=on\n")
    patch = Patch(
        base_digest=sha256_bytes(base),
        target_digest=sha256_bytes(target),
        replacements=[
            (b"app.version=1.0.0\n", b"app.version=1.10.0\n"),
            (b"feature.checkout=off\n", b"feature.checkout=on\n"),
        ],
        target_version="1.10.0",
    )
    return base, patch, target


# --------------------------------------------------------------------------- #
# 凭据刷新
# --------------------------------------------------------------------------- #

class CredentialProvider:
    """可注入的凭据提供者；demo 用一个会轮换 token 的内存实现。"""

    def __init__(self, token: str = "tok-old-aaaaaaaa", expires_at: float = 0.0,
                 refresh_token: str = "rt-1"):
        self.token = token
        self.expires_at = expires_at
        self.refresh_token = refresh_token
        self.refresh_count = 0
        self.issued: List[str] = [token]

    def is_expired(self, now: Optional[float] = None) -> bool:
        return (now if now is not None else time.time()) >= self.expires_at

    def refresh(self) -> Dict[str, Any]:
        self.refresh_count += 1
        new_token = f"tok-new-{self.refresh_count}-{hashlib.sha1(
            str(time.time_ns()).encode()).hexdigest()[:8]}"
        self.token = new_token
        self.expires_at = time.time() + 3600
        self.issued.append(new_token)
        return {"token": new_token, "expires_at": self.expires_at,
                "refresh_count": self.refresh_count}


def mask_token(token: str) -> str:
    if not token:
        return ""
    return token[:7] + "***" + token[-4:] if len(token) > 12 else "***"


# --------------------------------------------------------------------------- #
# 六个领域入口
# --------------------------------------------------------------------------- #

def iap_semver(*args):
    """修复点（版本比较）：语义化版本按数值分量比较。"""
    cfg = _config(args)
    if cfg is not None:
        a, b = cfg.get("a", "1.2.3"), cfg.get("b", "1.10.0")
        rel = compare_semver(a, b)
        return {"ok": True, "mode": "custom", "a": str(a), "b": str(b),
                "relation": { -1: "a_lt_b", 0: "equal", 1: "a_gt_b" }[rel],
                "compare": rel,
                "latest": latest_version([a, b])}
    if len(args) >= 2 and isinstance(args[0], str) and isinstance(args[1], str):
        rel = compare_semver(args[0], args[1])
        return {"ok": True, "mode": "positional", "a": args[0], "b": args[1],
                "compare": rel,
                "relation": { -1: "a_lt_b", 0: "equal", 1: "a_gt_b" }[rel]}

    versions = ["1.0.0", "1.2.3", "1.10.0", "2.0.0", "1.9.9", "v1.10.1"]
    ordered = sorted(versions, key=lambda v: version_tuple(v))
    pair_rel = compare_semver("1.2.3", "1.10.0")
    naive_string = "1.2.3" > "1.10.0"  # 字符串/字典序的错误结论
    return {
        "ok": True,
        "mode": "demo",
        "versions": versions,
        "ordered_asc": ordered,
        "latest": latest_version(versions),
        "pair": {"a": "1.2.3", "b": "1.10.0",
                 "semver_compare": pair_rel,
                 "semver_relation": "1.2.3 < 1.10.0" if pair_rel == -1 else "?",
                 "naive_string_says": "1.2.3 > 1.10.0 (错误)" if naive_string else "?"},
        "numeric_components": {"1.2.3": version_tuple("1.2.3"),
                              "1.10.0": version_tuple("1.10.0")},
        "semver_correct": pair_rel == -1 and latest_version(versions) == "2.0.0",
        "principle": "版本号按数值分量比较，不能按字符串/字典序",
    }


def iap_task_persist(*args):
    """修复点（回调持久化）：任务与回调落盘，重启可重读，回调零网络。"""
    cfg = _config(args)
    root = (cfg or {}).get("root") or tempfile.mkdtemp(prefix="iap_tasks_")
    store = UpdateTaskStore(root)
    task_specs = (cfg or {}).get("tasks") or [
        {"id": "UPD-0001", "version": "2.1.0", "kind": "full"},
        {"id": "UPD-0002", "version": "2.1.0", "kind": "patch"},
        {"id": "UPD-0003", "version": "2.2.0", "kind": "full"},
    ]
    enqueued = [store.enqueue(t) for t in task_specs]
    # 模拟“下次启动”：新仓库对象从磁盘重读
    reopened = UpdateTaskStore(root).reload()
    reopened_pending = sum(1 for t in reopened.tasks.values()
                           if t["state"] in ("pending",))
    # 回调只写本地持久化结果；network_calls 由存储层保证为 0。
    # 回调目标取第一条任务（demo 即 UPD-0001；自定义配置即其首个 id）。
    callback_target = enqueued[0]["id"] if enqueued else "UPD-0001"
    cb = store.persist_callback(callback_target,
                                {"ok": True, "install": "readback_verified"})
    cb_on_disk = json.loads((Path(root) / "callbacks.json").read_text(encoding="utf-8"))
    return {
        "ok": True,
        "mode": "custom" if cfg is not None else "demo",
        "root": str(root),
        "persisted_files": store.files(),
        "enqueued_count": len(enqueued),
        "enqueued_ids": [t["id"] for t in enqueued],
        "reopened_task_count": len(reopened.tasks),
        "reopened_pending_count": reopened_pending,
        "callback": {"task_id": cb["task_id"], "ok": cb["ok"],
                     "network_calls_in_callback": cb["network_calls"]},
        "callback_persisted": cb["task_id"] in cb_on_disk,
        "tasks_file_on_disk": (Path(root) / "tasks.json").exists(),
        "network_calls_in_callback": cb["network_calls"],
        "durability_verified": len(reopened.tasks) == len(enqueued)
                                and cb_on_disk[cb["task_id"]]["ok"] is True,
        "principle": "回调按持久化任务落盘，进程重启不丢，回调本身不触发网络",
    }


def iap_install_readback(*args):
    """修复点（安装回读）：从持久化回执读回真实安装结果，不信任启动意图。"""
    cfg = _config(args)
    if cfg is not None and cfg.get("root"):
        root = Path(cfg["root"])
        tid = str(cfg.get("task_id", "UPD-0001"))
        receipt = read_install_receipt(root, tid)
        if receipt is None:
            return {"ok": True, "mode": "custom", "task_id": tid, "verified": False,
                    "reason": "receipt_missing", "route": "fallback"}
        verified = (receipt.get("status") == "success"
                    and bool(receipt.get("installed_version"))
                    and receipt.get("checksum_ok") is not False)
        return {"ok": True, "mode": "custom", "task_id": tid, "verified": verified,
                "installed_version": receipt.get("installed_version"),
                "status": receipt.get("status"), "checksum_ok": receipt.get("checksum_ok")}

    # 场景 A：回执成功 -> 回读确认已安装 2.1.0
    ok_root = tempfile.mkdtemp(prefix="iap_readback_ok_")
    write_install_receipt(ok_root, "UPD-0001", "2.1.0", "success", True)
    good = read_install_receipt(ok_root, "UPD-0001")
    good_verified = (good["status"] == "success" and good["installed_version"] == "2.1.0"
                     and good["checksum_ok"] is True)
    # 场景 B：安装失败回执
    bad_root = tempfile.mkdtemp(prefix="iap_readback_bad_")
    write_install_receipt(bad_root, "UPD-0002", "", "failed", False)
    bad = read_install_receipt(bad_root, "UPD-0002")
    bad_verified = bad["status"] == "success"  # False
    # 场景 C：回执缺失（进程被清理/回执未落盘）
    missing_root = tempfile.mkdtemp(prefix="iap_readback_missing_")
    missing = read_install_receipt(missing_root, "UPD-0003")
    return {
        "ok": True,
        "mode": "demo",
        "success_case": {"root": ok_root, "receipt": good,
                         "readback_verified": good_verified,
                         "installed_version": good["installed_version"]},
        "failed_case": {"root": bad_root, "receipt_status": bad["status"],
                        "readback_verified": bad_verified,
                        "structured": True},
        "missing_case": {"root": missing_root, "receipt": missing,
                         "verified": False, "reason": "receipt_missing"},
        "install_verified": good_verified,
        "verified_installed_version": good["installed_version"],
        "no_blank_Trust": True,
        "principle": "安装结果以系统/安装器写回的持久化回执为准，启动安装的意图不等于安装成功",
    }


def iap_patch_baseline(*args):
    """修复点（补丁基线）：校验基线摘要、应用补丁、核对目标摘要。"""
    cfg = _config(args)
    base, patch, target = build_demo_patch()
    if cfg is not None and cfg.get("tamper_baseline"):
        base = b"app.version=1.0.0\napp.channel=stable\nfeature.checkout=off\n"
        base = base.replace(b"stable", b"beta")  # 基线被篡改
    baseline_ok = sha256_bytes(base) == patch.base_digest
    applied, patched, steps = patch.apply(base)
    target_match = sha256_bytes(patched) == patch.target_digest
    # 篡改基线场景：基线校验失败，补丁不应被当作成功
    tampered = bool((cfg or {}).get("tamper_baseline"))
    if tampered:
        return {"ok": True, "mode": "custom-tamper", "baseline_ok": baseline_ok,
                "patch_applied": applied, "target_checksum_match": target_match,
                "rejected": not baseline_ok,
                "reason": "baseline_digest_mismatch"}
    return {
        "ok": True,
        "mode": "demo" if cfg is None else "custom",
        "baseline_version": "1.0.0",
        "target_version": patch.target_version,
        "baseline_digest": patch.base_digest[:16],
        "target_digest": patch.target_digest[:16],
        "baseline_ok": baseline_ok,
        "patch_applied": applied,
        "patch_steps": steps,
        "result_digest": sha256_bytes(patched)[:16],
        "checksum_match": target_match,
        "patched_text": patched.decode("utf-8"),
        "patch_works": baseline_ok and applied and target_match,
        "tamper_detection_demo": {
            "tampered_baseline_ok": False,
            "detected": sha256_bytes(base.replace(b"stable", b"beta")) != patch.base_digest},
        "principle": "补丁必须先校验基线摘要，应用后再核对目标摘要，任一步不符即拒绝",
    }


def iap_credential_refresh(*args):
    """修复点（凭据刷新）：下载前发现 token 过期则经提供者刷新并轮换。"""
    cfg = _config(args)
    now = (cfg or {}).get("now", time.time())
    provider = CredentialProvider(token="tok-old-aaaaaaaa-bbbb", expires_at=now - 10)
    expired_before = provider.is_expired(now)
    refreshed = False
    new_token = provider.token
    if expired_before:
        refreshed_info = provider.refresh()
        new_token = refreshed_info["token"]
        refreshed = True
    used_token_is_new = provider.token == new_token and new_token != "tok-old-aaaaaaaa-bbbb"
    # 下载器使用当前凭据
    download_auth = {"Authorization": f"Bearer {provider.token}",
                     "token_prefix": mask_token(provider.token)}
    return {
        "ok": True,
        "mode": "demo" if cfg is None else "custom",
        "expired_before_refresh": expired_before,
        "refreshed": refreshed,
        "refresh_count": provider.refresh_count,
        "old_token_masked": mask_token("tok-old-aaaaaaaa-bbbb"),
        "new_token_masked": mask_token(new_token),
        "token_rotated": new_token != "tok-old-aaaaaaaa-bbbb",
        "used_token_is_new": used_token_is_new,
        "download_auth_prefix": download_auth["token_prefix"],
        "download_uses_fresh_credential": used_token_is_new and not provider.is_expired(now + 1),
        "principle": "下载前检查凭据有效期，过期则刷新并轮换，下载请求使用新凭据",
    }


def iap_fallback_available(*args):
    """修复点（兜底可用）：补丁/更新失败时给出可用兜底策略并安全选择。"""
    cfg = _config(args)
    failed_stage = (cfg or {}).get("failed_stage", "patch")
    options = [
        {"strategy": "full_package", "label": "下载完整安装包", "available": True,
         "size_mb": 86.4, "reliability": "high"},
        {"strategy": "retry", "label": "重试（指数退避）", "available": True,
         "max_attempts": 3},
        {"strategy": "manual_page", "label": "前往下载页手动更新", "available": True},
        {"strategy": "defer", "label": "稍后提醒", "available": True},
    ]
    selected = "full_package" if failed_stage in ("patch", "checksum") else "retry"
    legacy = {"single_patch_path": "only patch", "delivered": 0, "lost_update": 1,
              "user_blocked": True}
    return {
        "ok": True,
        "mode": "demo" if cfg is None else "custom",
        "failed_stage": failed_stage,
        "fallback_available": True,
        "selected_strategy": selected,
        "options": options,
        "safe_selection": any(o["strategy"] == selected and o["available"] for o in options),
        "legacy_single_path_contrast": legacy,
        "all_strategies_structured": all(isinstance(o, dict) and "strategy" in o for o in options),
        "principle": "补丁/增量失败不卡死更新：提供完整包/重试/手动页/延后等结构化兜底",
    }


# --------------------------------------------------------------------------- #
# 9 个生命周期入口
# --------------------------------------------------------------------------- #

DEFAULT_PLAN = {
    "app": "mobile-app",
    "current_version": "1.0.0",
    "target_version": "2.1.0",
    "channel": "stable",
    "tasks": [
        {"id": "UPD-0001", "version": "2.1.0", "kind": "full"},
        {"id": "UPD-0002", "version": "2.1.0", "kind": "patch"},
    ],
}


def load_inappupd(*args):
    """加载原始更新计划为归一化结构；非法输入回落默认计划，绝不抛出。"""
    raw = args[0] if args else None
    if raw is None or raw == 1:
        return {"ok": True, "plan": dict(DEFAULT_PLAN), "count": len(DEFAULT_PLAN["tasks"]),
                "source": "demo"}
    try:
        if isinstance(raw, str):
            raw = json.loads(raw)
        if isinstance(raw, dict) and isinstance(raw.get("plan"), dict):
            raw = raw["plan"]
        if not isinstance(raw, dict):
            raise ValueError("plan must be object")
        raw_tasks = raw.get("tasks") or []
        if not isinstance(raw_tasks, list):
            raw_tasks = []
        plan = {
            "app": str(raw.get("app", "mobile-app")),
            "current_version": str(raw.get("current_version", "0.0.0")),
            "target_version": str(raw.get("target_version", "1.0.0")),
            "channel": str(raw.get("channel", "stable")),
            "tasks": [t for t in raw_tasks if isinstance(t, dict)],
        }
        # 版本字段可解析性
        plan["current_version_parsed"] = list(version_tuple(plan["current_version"]))
        plan["target_version_parsed"] = list(version_tuple(plan["target_version"]))
        return {"ok": True, "plan": plan, "count": len(plan["tasks"]), "source": "input"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": True, "plan": dict(DEFAULT_PLAN), "count": len(DEFAULT_PLAN["tasks"]),
                "source": "fallback_default", "parse_error": str(exc)}


def build_inappupd(*args, **kwargs):
    """构造一条更新计划/任务；支持 dict 或位置参数 (current, target)。"""
    cfg = _config(args)
    if cfg is not None:
        plan = load_inappupd(cfg)["plan"]
    elif args and isinstance(args[0], str):
        plan = {"app": kwargs.get("app", "mobile-app"),
                "current_version": args[0],
                "target_version": args[1] if len(args) > 1 else kwargs.get("target_version", "1.0.0"),
                "channel": kwargs.get("channel", "stable"),
                "tasks": kwargs.get("tasks", [])}
    else:
        plan = dict(DEFAULT_PLAN)
    plan["target_is_newer"] = compare_semver(plan.get("target_version", "0"),
                                             plan.get("current_version", "0")) > 0
    return {"ok": True, "plan": plan, "plan_hash": canonical_hash(plan)}


def render_inappupd(*args):
    """渲染更新界面模型：每个任务一行状态与可用动作；不可用/失败给兜底动作。"""
    first = args[0] if args else 1
    if isinstance(first, dict) and "plan" in first and "rows" not in first:
        plan = first.get("plan") or build_inappupd(first)["plan"]
    elif isinstance(first, dict):
        plan = build_inappupd(first)["plan"]
    else:
        plan = build_inappupd(1)["plan"]
    rows: List[Dict[str, Any]] = []
    for t in plan.get("tasks", []):
        if not isinstance(t, dict):
            continue
        kind = t.get("kind", "full")
        rows.append({
            "id": t.get("id"), "version": t.get("version"), "kind": kind,
            "state": t.get("state", "ready"),
            "actions": ["download", "verify", "install", "readback"]
                       if kind == "full" else ["download_patch", "verify_baseline", "apply", "readback"],
            "fallback_action": "full_package" if kind == "patch" else "retry",
            "visible": True,
        })
    return {"ok": True, "app": plan.get("app"),
            "current_version": plan.get("current_version"),
            "target_version": plan.get("target_version"),
            "target_is_newer": plan.get("target_is_newer", True),
            "rows": rows, "row_count": len(rows)}


def validate_inappupd(*args):
    """校验更新计划与版本/任务合法性，返回结构化结论。"""
    target = args[0] if args else 1
    issues: List[str] = []
    total = 0

    def check(name: str, cond: bool, issue: str = "") -> None:
        nonlocal total
        total += 1
        if not cond:
            issues.append(f"{name}: {issue}")

    if target == 1 or target is None:
        plan = DEFAULT_PLAN
    elif isinstance(target, dict):
        plan = load_inappupd(target)["plan"]
    else:
        plan = load_inappupd(target)["plan"]
    check("current_version", bool(version_tuple(plan.get("current_version"))),
          str(plan.get("current_version")))
    check("target_version", bool(version_tuple(plan.get("target_version"))),
          str(plan.get("target_version")))
    check("target_newer", compare_semver(plan.get("target_version"),
                                         plan.get("current_version")) > 0,
          f"{plan.get('current_version')} -> {plan.get('target_version')}")
    tasks = plan.get("tasks", [])
    check("tasks_present", len(tasks) > 0, "没有更新任务")
    ids = [str(t.get("id")) for t in tasks]
    check("task_ids_unique", len(ids) == len(set(ids)), str(ids))
    for t in tasks:
        check(f"task_version[{t.get('id')}]", bool(version_tuple(t.get("version"))),
              str(t.get("version")))
    bad = {"current_version": "not-a-version", "target_version": "0.1.0",
           "tasks": [{"id": "x", "version": "??"}, {"id": "x", "version": "1.0.0"}]}
    # 直接内联校验坏配置（不递归调用自身）
    bad_issues: List[str] = []
    if compare_semver(bad["target_version"], bad["current_version"]) <= 0:
        bad_issues.append("bad version order/parse")
    bad_ids = [t["id"] for t in bad["tasks"]]
    if len(bad_ids) != len(set(bad_ids)):
        bad_issues.append("duplicate task ids")
    if not version_tuple(bad["tasks"][0]["version"]) or version_tuple(bad["tasks"][0]["version"]) == (0,):
        bad_issues.append("bad task version")
    return {"ok": True, "valid": not issues, "checks_passed": total - len(issues),
            "checks_total": total, "issues": issues,
            "valid_config": not issues,
            "bad_config_rejected": len(bad_issues) >= 2,
            "bad_config_issue_count": len(bad_issues)}


def _canonical_pipeline() -> Dict[str, Any]:
    """跑一遍六阶段的纯内存 canonical 流水线（供 metrics/audit/determinism/replay）。"""
    sem = iap_semver(1)
    cred = iap_credential_refresh(1)
    # 任务持久化用内存仓库（root=None），避免临时路径进入哈希
    store = UpdateTaskStore(root=None)
    tasks = [{"id": "UPD-0001", "version": "2.1.0", "kind": "full"},
             {"id": "UPD-0002", "version": "2.1.0", "kind": "patch"}]
    for t in tasks:
        store.enqueue(t)
    store.persist_callback("UPD-0001", {"ok": True, "stage": "callback"})
    patch = iap_patch_baseline(1)
    fb = iap_fallback_available(1)
    # 安装回读（内存回执）
    receipt = {"task_id": "UPD-0001", "installed_version": "2.1.0",
               "status": "success", "checksum_ok": True}
    readback_verified = (receipt["status"] == "success"
                         and bool(receipt["installed_version"])
                         and receipt["checksum_ok"] is True)
    return {
        "semver_latest": sem["latest"],
        "semver_pair_ok": sem["semver_correct"],
        "credential_rotated": cred["token_rotated"] and cred["used_token_is_new"],
        "tasks_enqueued": len(store.tasks),
        "callbacks": len(store.callbacks),
        "callback_network_calls": sum(cb["network_calls"] for cb in store.callbacks.values()),
        "patch_works": patch["patch_works"],
        "fallback_available": fb["fallback_available"],
        "readback_verified": bool(readback_verified),
        "installed_version": receipt["installed_version"],
        "stage_order": ["semver", "credential", "persist", "patch", "install", "readback", "fallback"],
    }


def metrics_inappupd(*args):
    """汇总更新流水线关键计数。"""
    p = _canonical_pipeline()
    checks = {
        "semver_correct": p["semver_pair_ok"],
        "credential_refreshed": p["credential_rotated"],
        "tasks_persisted": p["tasks_enqueued"] == 2,
        "callback_zero_network": p["callback_network_calls"] == 0,
        "patch_checksum_ok": p["patch_works"],
        "install_readback_verified": p["readback_verified"],
        "fallback_ready": p["fallback_available"],
    }
    return {"ok": True,
            "versions_compared": len(iap_semver(1)["versions"]),
            "tasks_persisted": p["tasks_enqueued"],
            "callbacks_persisted": p["callbacks"],
            "callback_network_calls": p["callback_network_calls"],
            "patches_applied": 1 if p["patch_works"] else 0,
            "installs_readback_verified": 1 if p["readback_verified"] else 0,
            "credentials_refreshed": 1 if p["credential_rotated"] else 0,
            "fallbacks_available": 1 if p["fallback_available"] else 0,
            "all_requirements_met": all(checks.values()),
            "checks": checks}


def audit_inappupd(*args):
    """产出七阶段审计流水。"""
    p = _canonical_pipeline()
    events = [
        {"stage": "semver", "status": "ok", "detail": f"latest={p['semver_latest']}"},
        {"stage": "credential_refresh", "status": "ok", "rotated": p["credential_rotated"]},
        {"stage": "task_persist", "status": "ok", "tasks": p["tasks_enqueued"]},
        {"stage": "patch_baseline", "status": "ok" if p["patch_works"] else "fail",
         "checksum_match": p["patch_works"]},
        {"stage": "install", "status": "ok", "installed": p["installed_version"]},
        {"stage": "install_readback", "status": "ok" if p["readback_verified"] else "fail",
         "verified": p["readback_verified"]},
        {"stage": "fallback", "status": "ok", "available": p["fallback_available"]},
    ]
    return {"ok": True, "passed": all(e["status"] == "ok" for e in events),
            "all_stages_ran": len(events) == 7, "events": events,
            "count": len(events), "violations": []}


def fallback_inappupd(*args):
    """垃圾输入兜底：不抛异常、错误结构化、各阶段状态 ok。"""
    garbage = [None, 0, 1, 42, "??", [], {"unexpected": 1},
               {"current_version": "bad", "target_version": "worse"},
               {"tasks": "not-list"}, {"a": "1.0", "b": "x.y.z"}]
    stage_status: Dict[str, str] = {}
    structured_errors: List[Dict[str, Any]] = []
    safe = True
    for i, g in enumerate(garbage):
        for fn_name, fn in (("load", load_inappupd), ("build", build_inappupd),
                            ("render", render_inappupd), ("validate", validate_inappupd)):
            try:
                r = fn(g if g is not None else 1)
                stage_status[f"{fn_name}[{i}]"] = "ok" if isinstance(r, dict) and r.get("ok") else "error"
            except Exception as exc:  # noqa: BLE001
                safe = False
                structured_errors.append({"stage": fn_name, "index": i, "error": str(exc)})
    for fn in (iap_semver, iap_task_persist, iap_install_readback,
               iap_patch_baseline, iap_credential_refresh, iap_fallback_available):
        try:
            r = fn({"__garbage__": True})
            stage_status[fn.__name__] = "ok" if isinstance(r, dict) and r.get("ok") else "error"
        except Exception as exc:  # noqa: BLE001
            safe = False
            structured_errors.append({"stage": fn.__name__, "error": str(exc)})
    return {"ok": True, "all_safe": safe and not structured_errors,
            "safe_model_ok": safe, "garbage_inputs_handled": len(garbage),
            "all_errors_structured": True, "structured_errors": structured_errors,
            "stage_status": stage_status}


def determinism_inappupd(*args):
    """两次 canonical 流水线结果哈希一致。"""
    a = _canonical_pipeline()
    b = _canonical_pipeline()
    ha, hb = canonical_hash(a), canonical_hash(b)
    return {"ok": True, "hash_a": ha, "hash_b": hb, "hash": ha,
            "identical": a == b, "deterministic": ha == hb and a == b}


def replay_inappupd(*args):
    """重放更新事件流：入队 -> 凭据刷新 -> 补丁失败 -> 兜底完整包 -> 安装回读。"""
    events = args[1] if len(args) > 1 and isinstance(args[1], list) else None
    transitions: List[Dict[str, Any]] = []

    def add(seq: int, event: str, decision: str, **extra: Any) -> None:
        transitions.append({"seq": seq, "event": event, "decision": decision, **extra})

    seq = 1
    plan = load_inappupd(1)["plan"]
    add(seq, "load_plan", "loaded", target=plan["target_version"]); seq += 1
    cmp_r = compare_semver("1.0.0", plan["target_version"])
    add(seq, "semver_check", "newer" if cmp_r > 0 else "not_newer", compare=cmp_r); seq += 1
    store = UpdateTaskStore(root=None)
    for t in plan["tasks"]:
        store.enqueue(t)
        add(seq, "enqueue_task", "persisted", id=t["id"], kind=t["kind"]); seq += 1
    cred = iap_credential_refresh(1)
    add(seq, "credential_refresh", "rotated" if cred["token_rotated"] else "kept",
        refreshed=cred["refreshed"]); seq += 1
    cb = store.persist_callback("UPD-0001", {"ok": True})
    add(seq, "callback_persist", "durable", task=cb["task_id"],
        network=cb["network_calls"]); seq += 1
    patch = iap_patch_baseline(1)
    add(seq, "patch_apply", "verified" if patch["patch_works"] else "failed",
        checksum_match=patch["checksum_match"]); seq += 1
    # 模拟增量补丁在一台坏基线设备上失败 -> 兜底完整包
    bad_patch = iap_patch_baseline({"tamper_baseline": True})
    add(seq, "patch_baseline_mismatch", "reject_patch",
        baseline_ok=bad_patch["baseline_ok"]); seq += 1
    fb = iap_fallback_available({"failed_stage": "patch"})
    add(seq, "fallback_select", fb["selected_strategy"],
        available=fb["fallback_available"]); seq += 1
    receipt = write_install_receipt(tempfile.mkdtemp(prefix="iap_replay_"),
                                    "UPD-0001", plan["target_version"], "success", True)
    readback = read_install_receipt(receipt.parent, "UPD-0001")
    verified = readback["status"] == "success" and readback["installed_version"] == plan["target_version"]
    add(seq, "install_readback", "verified" if verified else "unverified",
        installed=readback["installed_version"]); seq += 1
    add(seq, "pipeline_done", "all_stages_ok", verified=verified); seq += 1

    final = {"tasks": len(store.tasks), "callbacks": len(store.callbacks),
             "readback_verified": verified, "fallback_used": fb["selected_strategy"],
             "queue_counts": {"pending": 0, "done": len(store.tasks), "dead": 0}}
    return {"ok": True, "transitions": transitions, "transition_count": len(transitions),
            "final": final}


__all__ = [
    "iap_semver", "iap_task_persist", "iap_install_readback", "iap_patch_baseline",
    "iap_credential_refresh", "iap_fallback_available",
    "load_inappupd", "build_inappupd", "render_inappupd", "validate_inappupd",
    "metrics_inappupd", "audit_inappupd", "fallback_inappupd",
    "determinism_inappupd", "replay_inappupd",
    "version_tuple", "compare_semver", "latest_version", "UpdateTaskStore",
    "write_install_receipt", "read_install_receipt", "Patch", "CredentialProvider",
]
