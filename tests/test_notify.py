"""mobile.notify 六项修复的行为测试。

运行：``python3 -m pytest tests/test_notify.py -q``
覆盖：时区重算、跨日免打扰归一、按 id 覆盖登记/重装对账、权限真实回显、
点击数据存在性校验、清理回收，以及 15 入口契约与确定性/重放。
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

import mobile.notify as nf

REPO_ROOT = Path(__file__).resolve().parents[1]

ALL_ENTRIES = [
    "ntf_timezone_recompute", "ntf_dnd_normalize", "ntf_register_overwrite",
    "ntf_permission_state", "ntf_click_validate", "ntf_reclaim",
    "load_notify", "build_notify", "render_notify", "validate_notify",
    "metrics_notify", "audit_notify", "fallback_notify",
    "determinism_notify", "replay_notify",
]


# --------------------------------------------------------------------------- #
# 0. 15 入口契约：f(1) 必须返回带 ok=True 的 dict
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("name", ALL_ENTRIES)
def test_all_entries_demo_return_ok_dict(name):
    r = getattr(nf, name)(1)
    assert isinstance(r, dict), name
    assert r.get("ok") is True, name


def test_all_entries_survive_no_args():
    for name in ALL_ENTRIES:
        r = getattr(nf, name)()
        assert isinstance(r, dict) and r.get("ok") is True, name


# --------------------------------------------------------------------------- #
# 修复 1：通知按时区重算
# --------------------------------------------------------------------------- #
def test_timezone_demo_reproduces_midnight_bug_and_fixes():
    r = nf.ntf_timezone_recompute(1)
    assert r["bug_reproduced"] is True
    # 09:00 Asia/Shanghai 的绝对时刻在系统时区改成 UTC 后是 01:00（半夜）
    assert r["bug_after_system_tz_change"]["local_hour"] == 1
    assert r["bug_after_system_tz_change"]["rings_at_midnight"] is True
    # 重算后 UTC 与洛杉矶都仍是 09:00
    assert r["recompute_fixes"] is True
    assert all(x["morning_preserved"] for x in r["fixed_recompute"])
    assert {x["local_hour"] for x in r["fixed_recompute"]} == {9}


@pytest.mark.parametrize("tz", ["UTC", "Asia/Tokyo", "Europe/London",
                               "America/New_York", "Australia/Sydney", 8, -5])
def test_wall_clock_0900_preserved_under_every_timezone(tz):
    rem = {"id": "m", "title": "早会", "hhmm": "09:00", "tz": "Asia/Shanghai"}
    rows = nf.recompute_for_timezone([rem], tz, now_epoch=nf.DEMO_NOW_EPOCH,
                                     old_tz="Asia/Shanghai")
    row = rows[0]
    assert row["wall_clock_preserved"] is True
    assert row["new_local_hour"] == 9
    assert row["new_local_fire"][11:16] == "09:00"


def test_naive_absolute_epoch_shifts_when_viewed_elsewhere():
    rem = {"id": "m", "hhmm": "09:00", "tz": "Asia/Shanghai"}
    epoch, _ = nf.next_fire(rem, now_epoch=nf.DEMO_NOW_EPOCH, tz="Asia/Shanghai")
    assert nf.local_hour_at(epoch, "Asia/Shanghai") == 9
    assert nf.local_hour_at(epoch, "UTC") == 1  # 旧绝对时刻在新系统时区下偏移


def test_timezone_custom_dict_path():
    r = nf.ntf_timezone_recompute({
        "reminders": [{"id": "a", "hhmm": "07:30", "tz": "Asia/Shanghai"}],
        "from_tz": "Asia/Shanghai", "to_tz": "UTC", "now": nf.DEMO_NOW_EPOCH})
    assert r["ok"] and r["all_wall_clock_preserved"] is True
    assert r["rows"][0]["new_local_hour"] == 7


# --------------------------------------------------------------------------- #
# 修复 2：免打扰区间按跨日归一
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("when,expected", [
    ("21:59", False), ("22:00", True), ("22:01", True), ("22:30", True),
    ("23:00", True), ("23:59", True), ("00:00", True), ("00:30", True),
    ("02:00", True), ("07:59", True), ("08:00", False), ("08:01", False),
    ("12:00", False), ("18:00", False),
])
def test_cross_midnight_dnd_grid(when, expected):
    w = nf.normalize_dnd_window("22:00", "08:00")
    assert w.crosses_midnight is True
    assert w.segments == [(22 * 60, 1440), (0, 8 * 60)]
    assert w.is_active(when) is expected


@pytest.mark.parametrize("when", ["22:00", "23:00", "00:30", "02:00", "07:59"])
def test_legacy_direct_compare_always_misses_cross_midnight_night(when):
    assert nf.legacy_direct_compare("22:00", "08:00", when) is False


def test_legacy_swapped_covers_inverted_day_range():
    # 朴素交换得到补集 08:00~22:00：夜间点漏判、白天点误判
    assert nf.legacy_swapped_compare("22:00", "08:00", "02:00") is False
    assert nf.legacy_swapped_compare("22:00", "08:00", "12:00") is True


def test_non_cross_interval_normal_direct_semantics():
    w = nf.normalize_dnd_window("13:00", "14:00")
    assert w.crosses_midnight is False
    assert w.is_active("12:59") is False
    assert w.is_active("13:00") is True
    assert w.is_active("13:30") is True
    assert w.is_active("14:00") is False  # 半开区间右端点


def test_dnd_demo_entry_flags():
    r = nf.ntf_dnd_normalize(1)
    assert r["crosses_midnight"] is True
    assert r["fixed_silences_all_night"] is True
    assert r["legacy_direct_rings_all_night"] is True
    assert r["boundary_start_22_00_active"] is True
    assert r["boundary_end_08_00_inactive"] is True
    assert r["legacy_swapped_inverts_day_range"] is True


def test_dnd_custom_dict_path():
    r = nf.ntf_dnd_normalize({"start": "22:00", "end": "08:00", "at": "02:00"})
    assert r["fixed_active"] is True
    assert r["legacy_direct_active"] is False
    r2 = nf.ntf_dnd_normalize({"intervals": [{"start": "23:00", "end": "07:00"}],
                               "at": "03:00"})
    assert r2["active"] is True


# --------------------------------------------------------------------------- #
# 修复 3：登记按标识覆盖 / 重装对账
# --------------------------------------------------------------------------- #
def test_register_same_id_is_overwrite_not_duplicate():
    mgr = nf.NotificationManager(store=nf.NotifyStore(), system=nf.SystemNotifier(),
                                 now_epoch=nf.DEMO_NOW_EPOCH)
    rem = {"id": "evt-1", "title": "早会", "hhmm": "09:00"}
    r1 = mgr.register(rem)
    r2 = mgr.register(dict(rem, title="早会(改时间)"))
    assert r1["action"] == "registered"
    assert r2["action"] == "replaced"
    assert len(mgr.system.scheduled) == 1
    assert mgr.system.pending_ids() == ["evt-1"]
    # 第二次登记前取消过同 id 的旧系统通知
    assert any(c["id"] == "evt-1" and c["existed"] for c in mgr.system.cancel_log)


def test_register_different_ids_are_distinct():
    mgr = nf.NotificationManager(store=nf.NotifyStore(), system=nf.SystemNotifier(),
                                 now_epoch=nf.DEMO_NOW_EPOCH)
    mgr.register({"id": "a", "hhmm": "09:00"})
    mgr.register({"id": "b", "hhmm": "10:00"})
    assert set(mgr.system.pending_ids()) == {"a", "b"}


def test_reinstall_reconcile_cancels_all_stale_then_rebuilds():
    mgr = nf.NotificationManager(store=nf.NotifyStore(), system=nf.SystemNotifier(),
                                 now_epoch=nf.DEMO_NOW_EPOCH)
    # 模拟重装后系统里残留的旧通知
    mgr.system.schedule("old-1", "旧", nf.DEMO_NOW_EPOCH + 1, {})
    mgr.system.schedule("old-2", "旧", nf.DEMO_NOW_EPOCH + 2, {})
    mgr.system.schedule("keep-id", "旧安装的同 id", nf.DEMO_NOW_EPOCH + 3, {})
    rec = mgr.reinstall_reconcile([
        {"id": "keep-id", "hhmm": "09:00"},
        {"id": "new-id", "hhmm": "10:00"},
    ])
    assert set(rec["canceled_stale_ids"]) == {"old-1", "old-2", "keep-id"}
    assert rec["canceled_stale_count"] == 3
    assert rec["reregistered_count"] == 2
    assert rec["duplicate_count"] == 0
    assert set(rec["system_pending_ids"]) == {"keep-id", "new-id"}


def test_register_demo_entry_evidence():
    r = nf.ntf_register_overwrite(1)
    assert r["register_overwrite_works"] is True
    assert r["reinstall_reconcile_works"] is True
    assert r["duplicate_registration"]["one_event_one_notification"] is True
    assert set(r["reinstall"]["final_pending_ids"]) == {
        "morning-standup", "lunch-reminder", "evening-review"}
    assert "reminders.json" in r["persisted_files"]
    assert "scheduled.json" in r["persisted_files"]


# --------------------------------------------------------------------------- #
# 修复 4：权限按实际状态回显
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("perm,expected_on", [
    ("granted", True), ("denied", False), ("not_determined", False),
    ("revoked", False), ("GRANTED", True), ("weird", False)])
def test_switch_echo_follows_actual_permission(perm, expected_on):
    assert nf.switch_from_permission(perm, user_enabled=True)["switch_on"] is expected_on


def test_denied_permission_blocks_system_scheduling():
    mgr = nf.NotificationManager(store=nf.NotifyStore(), system=nf.SystemNotifier(),
                                 permission="denied", now_epoch=nf.DEMO_NOW_EPOCH)
    r = mgr.register({"id": "p", "hhmm": "09:00"})
    assert r["switch_on"] is False
    assert r["scheduled_on_system"] is False
    assert len(mgr.system.scheduled) == 0


def test_permission_revocation_cancels_existing_notifications():
    mgr = nf.NotificationManager(store=nf.NotifyStore(), system=nf.SystemNotifier(),
                                 permission="granted", now_epoch=nf.DEMO_NOW_EPOCH)
    mgr.register({"id": "p", "hhmm": "09:00"})
    assert len(mgr.system.scheduled) == 1
    out = mgr.apply_permission("denied")
    assert out["state"]["switch_on"] is False
    assert out["canceled_system_notifications"] == ["p"]
    assert len(mgr.system.scheduled) == 0


def test_permission_demo_entry():
    r = nf.ntf_permission_state(1)
    assert r["permission_denied_shows_off"] is True
    assert r["permission_denied_blocks_scheduling"] is True
    assert r["granted_shows_on_and_schedules"] is True
    assert r["legacy_was_wrong_when_denied"] is True
    assert r["echo_matches_actual_permission"] is True


# --------------------------------------------------------------------------- #
# 修复 5：点击按数据存在性校验
# --------------------------------------------------------------------------- #
def test_click_existing_opens_detail(tmp_path):
    mgr = nf._make_demo_manager(root=str(tmp_path / "store"))
    r = mgr.handle_click("morning-standup")
    assert r["found"] is True
    assert r["route"] == "reminder_detail"
    assert r["opened_blank_page"] is False
    assert r["title"] == "早会提醒"


def test_click_missing_falls_back_and_reclaims(tmp_path):
    lost = nf.NotificationManager(
        store=nf.NotifyStore(root=str(tmp_path / "lost")),
        system=nf.SystemNotifier(), permission="granted",
        now_epoch=nf.DEMO_NOW_EPOCH)
    ghost = "ghost-after-cleanup"
    lost.system.schedule(ghost, "残留", nf.DEMO_NOW_EPOCH + 999, {})
    r = lost.handle_click(ghost)
    assert r["found"] is False
    assert r["route"] == "reminder_list"
    assert r["action"] == "fallback_to_list"
    assert r["opened_blank_page"] is False
    assert r["stale_notification_canceled"] is True
    assert ghost not in lost.system.scheduled


def test_click_survives_process_restart_via_disk(tmp_path):
    root = str(tmp_path / "store")
    mgr = nf._make_demo_manager(root=root)
    # 新的 Store 对象在构造时即从磁盘加载已持久化的提醒（模拟进程重启）。
    fresh_store = nf.NotifyStore(root=root)
    assert fresh_store.reminder_exists("lunch-reminder") is True
    reloaded = nf.NotificationManager(
        store=fresh_store, system=nf.SystemNotifier(),
        now_epoch=nf.DEMO_NOW_EPOCH)
    r = reloaded.handle_click("lunch-reminder")
    assert r["found"] is True and r["route"] == "reminder_detail"


def test_click_demo_entry():
    r = nf.ntf_click_validate(1)
    assert r["valid_existing_opens_detail"] is True
    assert r["missing_falls_back_without_blank"] is True
    assert r["stale_notification_reclaimed_on_click"] is True
    assert r["blank_page_bug_reproduced_in_legacy"] is True


# --------------------------------------------------------------------------- #
# 修复 6：清理按通知回收
# --------------------------------------------------------------------------- #
def test_reclaim_reasons_and_keep_set():
    root = tempfile.mkdtemp(prefix="notify_test_reclaim_")
    reminders = [
        {"id": "keep-1", "hhmm": "09:00", "enabled": True},
        {"id": "keep-2", "hhmm": "18:00", "enabled": True},
        {"id": "deleted", "hhmm": "10:00", "enabled": True},
        {"id": "disabled", "hhmm": "11:00", "enabled": False},
        {"id": "expired", "hhmm": "00:01", "enabled": True},
    ]
    mgr = nf._make_demo_manager(root=root, reminders=reminders)
    mgr.store.delete_reminder("deleted")
    mgr.system.schedule("disabled", "off", nf.DEMO_NOW_EPOCH + 100, {})
    mgr.system.schedule("orphan", "ghost", nf.DEMO_NOW_EPOCH + 5, {})
    mgr.system.schedule("expired", "old", nf.DEMO_NOW_EPOCH - 1000, {})
    mgr.store.scheduled["expired"].update({"fire_at": nf.DEMO_NOW_EPOCH - 1000})
    res = mgr.reclaim()
    assert res["reclaimed_ids"] == ["deleted", "disabled", "expired", "orphan"]
    assert res["kept_ids"] == ["keep-1", "keep-2"]
    reasons = {x["id"]: x["reason"] for x in res["reclaimed"]}
    assert reasons["deleted"] == "orphan_data_missing"
    assert reasons["disabled"] == "reminder_disabled"
    assert reasons["expired"] == "expired_past_fire"
    assert reasons["orphan"] == "orphan_data_missing"
    assert set(mgr.system.pending_ids()) == {"keep-1", "keep-2"}
    disk = json.loads((Path(root) / "scheduled.json").read_text(encoding="utf-8"))
    assert set(disk.keys()) == {"keep-1", "keep-2"}


def test_reclaim_demo_entry():
    r = nf.ntf_reclaim(1)
    assert r["reclaim_matches_expectation"] is True
    assert r["disk_reconciled"] is True
    assert r["no_orphan_left"] is True
    assert r["reclaimed_count"] == 4


# --------------------------------------------------------------------------- #
# 生命周期：validate / fallback / determinism / replay / render / metrics / audit
# --------------------------------------------------------------------------- #
def test_validate_demo_and_bad_config():
    v = nf.validate_notify(1)
    assert v["valid"] is True
    assert v["checks_passed"] == v["checks_total"]
    assert v["bad_config_rejected"] is True
    assert v["bad_config_issue_count"] >= 2


def test_fallback_handles_garbage_without_errors():
    fb = nf.fallback_notify(1)
    assert fb["all_safe"] is True
    assert fb["structured_errors"] == []
    assert all(status == "ok" for status in fb["stage_status"].values())


def test_determinism_is_stable():
    d = nf.determinism_notify(1)
    assert d["deterministic"] is True
    assert isinstance(d["hash"], str) and len(d["hash"]) == 16


def test_replay_transitions_and_final_state():
    rp = nf.replay_notify(1)
    assert rp["ok"] is True
    assert rp["transition_count"] >= 11
    decisions = [t["decision"] for t in rp["transitions"]]
    assert "overwrite_by_id" in decisions
    assert "recompute_wall_clock" in decisions
    assert "switch_off_echo" in decisions
    assert "reminder_list" in decisions
    assert rp["final"]["system_pending_count"] == 3
    assert rp["final"]["queue_counts"]["pending"] == 3


def test_render_reflects_permission_switch():
    r = nf.render_notify(1)
    assert r["ok"] and r["switch"]["switch_on"] is True
    assert r["row_count"] == 3
    assert all("next_local_fire" in row for row in r["rows"])
    denied = nf.render_notify({"permission": "denied", "reminders": nf.demo_reminders()})
    assert denied["switch"]["switch_on"] is False
    assert denied["visible_switch_on"] is False


def test_metrics_and_audit():
    m = nf.metrics_notify(1)
    assert m["all_requirements_met"] is True
    assert m["notifications_reclaimed"] >= 1
    a = nf.audit_notify(1)
    assert a["passed"] is True and a["all_stages_ran"] is True
    assert a["violations"] == [] and a["event_count"] >= 7


def test_load_skips_invalid_entries():
    r = nf.load_notify({"reminders": [
        {"id": "ok", "hhmm": "09:00"},
        {"id": "", "hhmm": "bad"},
        "not-a-dict",
    ]})
    assert r["loaded"] == 1
    assert r["reminders"][0]["id"] == "ok"
    assert len(r["skipped"]) == 2


def test_custom_dict_paths_all_six_robust():
    for fn, cfg in [
        (nf.ntf_timezone_recompute, {"reminders": [{"id": "a", "hhmm": "09:00"}]}),
        (nf.ntf_dnd_normalize, {"start": "23:00", "end": "07:00", "at": "03:00"}),
        (nf.ntf_register_overwrite, {"reminders": [{"id": "a", "hhmm": "09:00"}]}),
        (nf.ntf_permission_state, {"permission": "denied"}),
        (nf.ntf_click_validate, {}),
        (nf.ntf_reclaim, {}),
    ]:
        r = fn(cfg)
        assert isinstance(r, dict) and r["ok"] is True, fn.__name__


# --------------------------------------------------------------------------- #
# 跨进程：提醒数据真正落盘后，另一个 Python 进程可读取（点击校验的数据基础）
# --------------------------------------------------------------------------- #
def test_persistence_cross_process_roundtrip():
    root = tempfile.mkdtemp(prefix="notify_xproc_")
    code_write = f"""
import sys
sys.path.insert(0, {str(REPO_ROOT)!r})
import mobile.notify as nf
store = nf.NotifyStore(root={root!r})
mgr = nf.NotificationManager(store=store, system=nf.SystemNotifier(),
                             now_epoch=nf.DEMO_NOW_EPOCH)
mgr.register({{"id": "xproc-1", "title": "跨进程早会", "hhmm": "09:00",
              "tz": "Asia/Shanghai", "payload": {{"ref": "X1"}}}})
print("WROTE", len(store.reminders))
"""
    out_w = subprocess.run([sys.executable, "-I", "-c", code_write],
                           capture_output=True, text=True)
    assert out_w.returncode == 0, out_w.stderr
    assert "WROTE 1" in out_w.stdout
    assert (Path(root) / "reminders.json").exists()

    code_read = f"""
import sys, json
sys.path.insert(0, {str(REPO_ROOT)!r})
import mobile.notify as nf
store = nf.NotifyStore(root={root!r}).reload()
rem = store.get_reminder("xproc-1")
print("READ", rem is not None, rem["title"] if rem else None,
      rem.get("payload", {{}}).get("ref") if rem else None)
"""
    out_r = subprocess.run([sys.executable, "-I", "-c", code_read],
                           capture_output=True, text=True)
    assert out_r.returncode == 0, out_r.stderr
    assert "READ True 跨进程早会 X1" in out_r.stdout, out_r.stdout


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
