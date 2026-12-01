"""mobile.inappupd 六项应用内更新行为的深度测试。

运行：``python3 -m pytest tests/test_inappupd_deep.py -q``
"""
import json
import sys
import tempfile
from pathlib import Path

import pytest

import mobile.inappupd as iup


ENTRIES = [
    "iap_semver", "iap_task_persist", "iap_install_readback",
    "iap_patch_baseline", "iap_credential_refresh", "iap_fallback_available",
    "load_inappupd", "build_inappupd", "render_inappupd", "validate_inappupd",
    "metrics_inappupd", "audit_inappupd", "fallback_inappupd",
    "determinism_inappupd", "replay_inappupd",
]


@pytest.mark.parametrize("name", ENTRIES)
def test_all_entries_ok_dict(name):
    r = getattr(iup, name)(1)
    assert isinstance(r, dict) and r.get("ok") is True, name


# 1. 语义版本
def test_semver_numeric_components_not_lexicographic():
    assert iup.compare_semver("1.2.3", "1.10.0") == -1
    assert iup.compare_semver("1.10.0", "1.9.9") == 1
    assert iup.compare_semver("2.0.0", "2.0.0") == 0
    assert iup.version_tuple("v1.10.1") == (1, 10, 1)
    r = iup.iap_semver(1)
    assert r["semver_correct"] is True
    assert r["latest"] == "2.0.0"
    assert r["pair"]["semver_compare"] == -1


def test_semver_custom_dict():
    r = iup.iap_semver({"a": "3.0.0", "b": "2.9.9"})
    assert r["compare"] == 1 and r["latest"] == "3.0.0"


# 2. 任务持久化 + 回调零网络
def test_task_persist_durability_and_callback(tmp_path):
    root = str(tmp_path / "tasks")
    r = iup.iap_task_persist({"root": root, "tasks": [
        {"id": "T1", "version": "2.1.0"}, {"id": "T2", "version": "2.1.0"}]})
    assert r["enqueued_count"] == 2
    assert r["reopened_task_count"] == 2
    assert r["network_calls_in_callback"] == 0
    assert r["callback_persisted"] is True
    assert (Path(root) / "tasks.json").exists()
    assert (Path(root) / "callbacks.json").exists()
    # 重新打开仓库能读到回调结果
    store = iup.UpdateTaskStore(root).reload()
    assert store.callbacks["T1"]["ok"] is True
    assert store.tasks["T1"]["state"] == "callback_done"


# 3. 安装结果回读
def test_install_readback_success_and_missing(tmp_path):
    ok_root = tmp_path / "ok"
    iup.write_install_receipt(ok_root, "T1", "2.1.0", "success", True)
    r = iup.iap_install_readback({"root": str(ok_root), "task_id": "T1"})
    assert r["verified"] is True and r["installed_version"] == "2.1.0"
    miss = iup.iap_install_readback({"root": str(tmp_path / "none"), "task_id": "X"})
    assert miss["verified"] is False and miss["reason"] == "receipt_missing"
    demo = iup.iap_install_readback(1)
    assert demo["install_verified"] is True
    assert demo["missing_case"]["receipt"] is None


# 4. 补丁基线 + 摘要
def test_patch_baseline_apply_and_checksum():
    r = iup.iap_patch_baseline(1)
    assert r["baseline_ok"] is True
    assert r["patch_applied"] is True
    assert r["checksum_match"] is True
    assert "app.version=1.10.0" in r["patched_text"]
    assert "feature.checkout=on" in r["patched_text"]


def test_patch_tampered_baseline_rejected():
    r = iup.iap_patch_baseline({"tamper_baseline": True})
    assert r["baseline_ok"] is False
    assert r["rejected"] is True


def test_patch_apply_missing_old_returns_false():
    base, patch, _ = iup.build_demo_patch()
    bad_patch = iup.Patch(base_digest=patch.base_digest, target_digest=patch.target_digest,
                          replacements=[(b"does-not-exist", b"x")])
    ok, _out, steps = bad_patch.apply(base)
    assert ok is False and steps[0]["applied"] is False


# 5. 凭据刷新轮换
def test_credential_refresh_rotates_expired_token():
    r = iup.iap_credential_refresh(1)
    assert r["expired_before_refresh"] is True
    assert r["refreshed"] is True
    assert r["token_rotated"] is True
    assert r["used_token_is_new"] is True
    assert r["old_token_masked"] != r["new_token_masked"]


def test_credential_provider_fresh_token_not_expired():
    p = iup.CredentialProvider(token="t", expires_at=0.0)
    assert p.is_expired(now=1000) is True
    info = p.refresh()
    assert p.is_expired(now=time_now()) is False
    assert info["refresh_count"] == 1


def time_now():
    import time
    return time.time()


# 6. 兜底可用
def test_fallback_options_and_selection():
    r = iup.iap_fallback_available({"failed_stage": "patch"})
    assert r["fallback_available"] is True
    assert r["selected_strategy"] == "full_package"
    assert r["safe_selection"] is True
    strategies = {o["strategy"] for o in r["options"]}
    assert {"full_package", "retry", "manual_page", "defer"} <= strategies
    demo = iup.iap_fallback_available(1)
    assert demo["legacy_single_path_contrast"]["lost_update"] == 1


# 生命周期
def test_validate_demo_and_bad():
    v = iup.validate_inappupd(1)
    assert v["valid"] is True and v["checks_passed"] == v["checks_total"]
    assert v["bad_config_rejected"] is True


def test_fallback_garbage_safe():
    fb = iup.fallback_inappupd(1)
    assert fb["all_safe"] is True and fb["structured_errors"] == []
    assert all(s == "ok" for s in fb["stage_status"].values())


def test_determinism():
    d = iup.determinism_inappupd(1)
    assert d["deterministic"] is True and len(d["hash"]) == 16


def test_replay_sequence():
    rp = iup.replay_inappupd(1)
    assert rp["transition_count"] >= 10
    decisions = [t["decision"] for t in rp["transitions"]]
    assert "verified" in decisions
    assert rp["final"]["readback_verified"] is True
    assert rp["final"]["fallback_used"] == "full_package"


def test_audit_metrics_render():
    a = iup.audit_inappupd(1)
    assert a["all_stages_ran"] is True and a["passed"] is True and a["violations"] == []
    m = iup.metrics_inappupd(1)
    assert m["all_requirements_met"] is True
    rv = iup.render_inappupd(1)
    assert rv["row_count"] == 2 and rv["target_is_newer"] is True


def test_load_garbage_falls_back():
    r = iup.load_inappupd("not json {{{")
    assert r["ok"] and r["source"] == "fallback_default"
    r2 = iup.load_inappupd({"tasks": ["not-a-dict", {"id": "ok"}]})
    assert len(r2["plan"]["tasks"]) == 1
