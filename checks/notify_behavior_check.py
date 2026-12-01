"""通知六项修复的行为自检（不依赖 pytest，纯标准库）。

运行：
    python3 -I checks/notify_behavior_check.py
脚本自行把仓库根加入 sys.path；全部通过退出码 0，否则 1。
"""
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

import mobile.notify as mod  # noqa: E402

ok = True


def check(name, cond, detail=""):
    global ok
    status = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
    print(f"[{status}] {name} {detail}")


# ---------------------------------------------------------------- 0. 契约入口
ENTRIES = [
    "ntf_timezone_recompute", "ntf_dnd_normalize", "ntf_register_overwrite",
    "ntf_permission_state", "ntf_click_validate", "ntf_reclaim",
    "load_notify", "build_notify", "render_notify", "validate_notify",
    "metrics_notify", "audit_notify", "fallback_notify",
    "determinism_notify", "replay_notify",
]
for name in ENTRIES:
    r = getattr(mod, name)(1)
    check(f"{name}(1) ok-dict", isinstance(r, dict) and r.get("ok") is True,
          f"keys={len(r)}")

# ---------------------------------------------------------------- 1. 时区重算
tz = mod.ntf_timezone_recompute(1)
check("tz: 旧绝对时刻在 UTC 下变成凌晨 1 点（缺陷复现）",
      tz["bug_reproduced"] is True
      and tz["bug_after_system_tz_change"]["local_hour"] == 1,
      f"naive_hour={tz['bug_after_system_tz_change']['local_hour']}")
check("tz: 重算后 UTC/洛杉矶 都是 09:00（早会不再半夜响）",
      tz["recompute_fixes"] is True
      and all(x["local_hour"] == 9 and x["morning_preserved"]
              for x in tz["fixed_recompute"]),
      str([(x["new_tz"], x["local_fire"]) for x in tz["fixed_recompute"]]))
for zone in ("UTC", "Asia/Tokyo", "America/New_York", 8, -5):
    rows = mod.recompute_for_timezone(
        [{"id": "m", "hhmm": "09:00", "tz": "Asia/Shanghai"}],
        zone, now_epoch=mod.DEMO_NOW_EPOCH, old_tz="Asia/Shanghai")
    check(f"tz: 任意时区 {zone} 钟点保持 09:00",
          rows[0]["wall_clock_preserved"] and rows[0]["new_local_hour"] == 9,
          rows[0]["new_local_fire"])

# ---------------------------------------------------------------- 2. 跨日区间
dnd = mod.ntf_dnd_normalize(1)
check("dnd: 22:00-08:00 识别为跨零点", dnd["crosses_midnight"] is True
      and dnd["window"]["segments"][0][:2] == [22 * 60, 1440])
check("dnd: 夜间 6 个探针点全部被归一化区间静默",
      dnd["fixed_silences_all_night"] is True,
      f"{dnd['night_points_silenced_by_fixed']}/{dnd['night_points_total']}")
check("dnd: 旧直接比较夜间全部漏判（整晚都在响）",
      dnd["legacy_direct_rings_all_night"] is True)
check("dnd: 朴素交换把白天补集误判为免打扰（判断反了）",
      dnd["legacy_swapped_inverts_day_range"] is True)
w = mod.normalize_dnd_window("22:00", "08:00")
for t, want in [("22:00", True), ("23:30", True), ("02:00", True),
                ("07:59", True), ("08:00", False), ("12:00", False), ("21:59", False)]:
    check(f"dnd grid {t} -> {want}", w.is_active(t) is want)
check("dnd: 非跨日 13:00-14:00 半开区间",
      mod.normalize_dnd_window("13:00", "14:00").is_active("13:30") is True
      and mod.normalize_dnd_window("13:00", "14:00").is_active("14:00") is False)

# ---------------------------------------------------------------- 3. 标识覆盖
reg = mod.ntf_register_overwrite(1)
dup = reg["duplicate_registration"]
check("reg: 首次 registered、重复登记 replaced",
      dup["first_action"] == "registered" and dup["second_action"] == "replaced",
      f"{dup['first_action']}/{dup['second_action']}")
check("reg: 同 id 重复登记后系统侧只有 1 条（一次事件不响两次）",
      dup["one_event_one_notification"] is True
      and dup["system_count_after_repeat"] == 1
      and dup["cancel_previous_calls"] == 1,
      str(dup))
ri = reg["reinstall"]
check("reg: 重装对账取消全部旧通知（含 legacy-old-1/2 与同 id 旧记录）",
      ri["old_notifications_canceled"] is True and ri["canceled_count"] >= 3,
      str(ri["canceled_stale_ids"]))
check("reg: 重建后每个标识恰好一条、无重复",
      ri["exactly_one_per_id"] is True and ri["duplicate_count"] == 0
      and sorted(ri["final_pending_ids"]) == [
          "evening-review", "lunch-reminder", "morning-standup"],
      str(ri["final_pending_ids"]))
check("reg: 提醒与调度清单真实落盘",
      set(reg["persisted_files"]) >= {"reminders.json", "scheduled.json"},
      str(reg["persisted_files"]))

# ---------------------------------------------------------------- 4. 权限回显
perm = mod.ntf_permission_state(1)
check("perm: 权限被拒时开关回显关闭",
      perm["permission_denied_shows_off"] is True)
check("perm: 权限被拒时登记不进入系统调度队列",
      perm["permission_denied_blocks_scheduling"] is True)
check("perm: granted 时开关开且真实调度",
      perm["granted_shows_on_and_schedules"] is True)
check("perm: 旧乐观逻辑在被拒时错误显示开启（缺陷对照）",
      perm["legacy_was_wrong_when_denied"] is True)
check("perm: 三种权限回显与实际一致", perm["echo_matches_actual_permission"] is True)
for p, on in [("granted", True), ("denied", False), ("not_determined", False)]:
    check(f"perm pure echo {p} -> switch_on={on}",
          mod.switch_from_permission(p, True)["switch_on"] is on)

# ---------------------------------------------------------------- 5. 点击校验
clk = mod.ntf_click_validate(1)
check("click: 数据存在 -> 打开详情",
      clk["valid_existing_opens_detail"] is True
      and clk["normal_click"]["route"] == "reminder_detail")
check("click: 数据缺失 -> 回退列表、不打开空白页、回收通知",
      clk["missing_falls_back_without_blank"] is True
      and clk["ghost_click"]["route"] == "reminder_list"
      and clk["ghost_click"]["opened_blank_page"] is False
      and clk["stale_notification_reclaimed_on_click"] is True,
      str(clk["ghost_click"]))
check("click: 旧无校验路由对缺失数据产出空白页（缺陷复现）",
      clk["blank_page_bug_reproduced_in_legacy"] is True)

# ---------------------------------------------------------------- 6. 清理回收
rec = mod.ntf_reclaim(1)
check("reclaim: 回收集合精确为 deleted/disabled/expired/ghost",
      rec["reclaim_matches_expectation"] is True,
      f"reclaimed={rec['reclaimed_ids']} kept={rec['kept_ids']}")
check("reclaim: 磁盘 scheduled.json 只保留有效两条",
      rec["disk_reconciled"] is True and rec["scheduled_on_disk_ids"] == ["keep-ok-1", "keep-ok-2"],
      str(rec["scheduled_on_disk_ids"]))
check("reclaim: 失配通知在系统侧全部消失", rec["no_orphan_left"] is True)
reasons = {x["id"]: x["reason"] for x in rec["reclaim_result"]["reclaimed"]}
check("reclaim: 原因区分 数据缺失/已禁用/已过期",
      reasons.get("deleted-reminder") == "orphan_data_missing"
      and reasons.get("disabled-reminder") == "reminder_disabled"
      and reasons.get("expired-past") == "expired_past_fire"
      and reasons.get("ghost-reinstall-orphan") == "orphan_data_missing",
      json.dumps(reasons, ensure_ascii=False))

# ---------------------------------------------------------------- 7. 生命周期
v = mod.validate_notify(1)
check("validate: demo 全过且非法配置被拒",
      v["valid"] is True and v["checks_passed"] == v["checks_total"]
      and v["bad_config_rejected"] is True,
      f"{v['checks_passed']}/{v['checks_total']} bad={v['bad_config_issue_count']}")
fb = mod.fallback_notify(1)
check("fallback: 垃圾输入全部安全、无结构化错误、各阶段 ok",
      fb["all_safe"] is True and fb["structured_errors"] == []
      and all(s == "ok" for s in fb["stage_status"].values()),
      str(fb["structured_errors"])[:200])
dt = mod.determinism_notify(1)
check("determinism: 两次运行哈希一致", dt["deterministic"] is True, dt["hash"])
rp = mod.replay_notify(1)
check("replay: >=11 条转移且最终系统待发=3",
      rp["ok"] is True and rp["transition_count"] >= 11
      and rp["final"]["system_pending_count"] == 3,
      f"transitions={rp['transition_count']} final={rp['final']}")
au = mod.audit_notify(1)
check("audit: 六阶段全部留痕且无违规",
      au["all_stages_ran"] is True and au["violations"] == []
      and au["event_count"] >= 7, f"events={au['event_count']}")
mt = mod.metrics_notify(1)
check("metrics: 六项要求全部满足", mt["all_requirements_met"] is True,
      json.dumps(mt["checks"], ensure_ascii=False))
rv = mod.render_notify(1)
check("render: 开关按权限回显开启、3 行提醒带下次本地时间",
      rv["switch"]["switch_on"] is True and rv["row_count"] == 3
      and all(r["next_local_fire"][11:16] for r in rv["rows"]))

print()
print("ALL PASS" if ok else "SOME FAILED")
sys.exit(0 if ok else 1)
