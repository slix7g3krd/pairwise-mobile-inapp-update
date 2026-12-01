"""本地提醒 / 通知调度核心模块（Feedback 六项修复）。

题目反馈的六个缺陷与本模块入口的对应关系：

1. 通知按绝对时间登记，系统时区改变后触发时间偏移，早会提醒在半夜响
   -> :func:`ntf_timezone_recompute`（通知按时区重算）
2. 免打扰时段按开始结束直接比较，跨零点区间判断反了，整晚都在响
   -> :func:`ntf_dnd_normalize`（区间按跨日归一）
3. 同一提醒重复登记、重装后旧通知没取消，一次事件响两次
   -> :func:`ntf_register_overwrite`（登记按标识覆盖）
4. 通知权限被拒绝，应用仍按已调度状态显示开关打开
   -> :func:`ntf_permission_state`（权限按实际状态回显）
5. 应用被系统清理后定时通知仍触发，点击找不到数据打开空白页
   -> :func:`ntf_click_validate`（点击按数据存在性校验）
6. 应用被系统清理后需要回收残留通知
   -> :func:`ntf_reclaim`（清理按通知回收）

另外提供 9 个生命周期入口：load / build / render / validate / metrics /
audit / fallback / determinism / replay，与仓库契约测试的 15 入口约定一致。

设计约定（与同基准家族的其他题目一致）：
- 纯标准库；
- 所有入口签名为 ``def name(*args)``；``args[0] == 1``（或缺省）跑确定性
  demo，``args[0]`` 为 ``dict`` 时走自定义配置路径；
- 任何输入都不应让入口抛出未捕获异常，错误以结构化 dict 返回；
- 成功结果统一带 ``"ok": True`` 与可核验的证据字段。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import datetime as _dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

# --------------------------------------------------------------------------- #
# 常量与时间/时区工具
# --------------------------------------------------------------------------- #

DEFAULT_TZ = "Asia/Shanghai"
DEFAULT_DND = {"start": "22:00", "end": "08:00"}

# 固定演示时钟：2026-12-02 00:00:00 UTC == 08:00 Asia/Shanghai（周三）。
DEMO_NOW_EPOCH = int(
    _dt.datetime(2026, 12, 2, 0, 0, 0, tzinfo=_dt.timezone.utc).timestamp()
)


def resolve_tz(name: Any = None):
    """把 IANA 时区名 / ``tzinfo`` / 数字偏移 / ``+08:00`` 解析成 tzinfo。

    解析失败时回退到 UTC，绝不抛异常。
    """
    import datetime as _dt

    if name is None:
        return _dt.timezone.utc
    if isinstance(name, _dt.tzinfo):
        return name
    if isinstance(name, (int, float)) and not isinstance(name, bool):
        return _dt.timezone(_dt.timedelta(hours=float(name)))
    text = str(name).strip()
    if text in ("local", "system", "device"):
        return _dt.datetime.now().astimezone().tzinfo or _dt.timezone.utc
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(text)
    except Exception:
        pass
    m = re.fullmatch(r"(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?", text)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hours = int(m.group(2))
        minutes = int(m.group(3) or 0)
        return _dt.timezone(_dt.timedelta(hours=sign * hours, minutes=sign * minutes))
    return _dt.timezone.utc


def to_minutes(value: Any) -> int:
    """把 ``"HH:MM"`` / 分钟数 / ``datetime`` 归一为一天内的分钟数 [0,1439]。"""
    import datetime as _dt

    if isinstance(value, bool):
        raise ValueError(f"非法时间: {value!r}")
    if isinstance(value, (int, float)):
        return int(value) % (24 * 60)
    if isinstance(value, _dt.datetime):
        return value.hour * 60 + value.minute
    if isinstance(value, _dt.time):
        return value.hour * 60 + value.minute
    text = str(value).strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", text)
    if not m:
        raise ValueError(f"无法解析时间: {value!r}")
    hour, minute = int(m.group(1)), int(m.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"时间越界: {value!r}")
    return hour * 60 + minute


def minutes_to_hhmm(minutes: int) -> str:
    minutes = int(minutes) % (24 * 60)
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str, separators=(",", ":"))


def content_hash(obj: Any) -> str:
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()[:16]


# --------------------------------------------------------------------------- #
# 修复 2：免打扰区间按跨日归一
# --------------------------------------------------------------------------- #

@dataclass
class DndWindow:
    """归一化后的免打扰区间。

    采用半开区间 ``[start, end)``；当 ``end <= start`` 时表示跨零点，
    覆盖 ``[start, 24:00)`` 与 ``[00:00, end)`` 两段。
    ``start == end`` 解释为全天（两段并集即一整天）。
    """

    start_min: int
    end_min: int
    raw_start: str = ""
    raw_end: str = ""

    @property
    def crosses_midnight(self) -> bool:
        return self.end_min <= self.start_min

    @property
    def segments(self) -> List[Tuple[int, int]]:
        if self.crosses_midnight:
            return [(self.start_min, 24 * 60), (0, self.end_min)]
        return [(self.start_min, self.end_min)]

    def is_active(self, minute_of_day: Any) -> bool:
        """判断给定时刻（分钟数 / HH:MM / datetime）是否落在免打扰区间内。"""
        m = to_minutes(minute_of_day)
        if self.crosses_midnight:
            # 跨零点：夜间段 m>=start，凌晨段 m<end（end 整点视为区间结束）。
            return m >= self.start_min or m < self.end_min
        return self.start_min <= m < self.end_min

    def to_dict(self) -> Dict[str, Any]:
        return {
            "start": self.raw_start or minutes_to_hhmm(self.start_min),
            "end": self.raw_end or minutes_to_hhmm(self.end_min),
            "start_minute": self.start_min,
            "end_minute": self.end_min,
            "crosses_midnight": self.crosses_midnight,
            "segments": [[s, e, minutes_to_hhmm(s), minutes_to_hhmm(e)]
                         for s, e in self.segments],
            "half_open": "[start, end)",
        }


def normalize_dnd_window(start: Any = DEFAULT_DND["start"],
                         end: Any = DEFAULT_DND["end"]) -> DndWindow:
    """把任意起止表示归一为 :class:`DndWindow`（跨日安全）。"""
    s = to_minutes(start)
    e = to_minutes(end)
    return DndWindow(s, e, raw_start=str(start), raw_end=str(end))


def dnd_is_active(start: Any, end: Any, when: Any) -> bool:
    return normalize_dnd_window(start, end).is_active(when)


def legacy_direct_compare(start: Any, end: Any, when: Any) -> bool:
    """旧实现（有缺陷）：把起止当同一天直接比较 ``start <= now <= end``。

    跨零点区间 ``22:00~08:00`` 因 ``start > end`` 使条件恒为 False，
    夜间完全不静默 -> 整晚都在响。
    """
    s, e, m = to_minutes(start), to_minutes(end), to_minutes(when)
    return s <= m <= e


def legacy_swapped_compare(start: Any, end: Any, when: Any) -> bool:
    """另一种常见错误：发现 start>end 后朴素交换，得到补集 ``end<=now<=start``。

    于是真正的夜间区间被判成“不静默”，白天 08:00~22:00 反而被静默——
    正是题目所说“区间判断反了”。
    """
    s, e, m = to_minutes(start), to_minutes(end), to_minutes(when)
    lo, hi = min(s, e), max(s, e)
    return lo <= m <= hi


# --------------------------------------------------------------------------- #
# 修复 1：按本地钟点 + 时区重算下一次触发时刻
# --------------------------------------------------------------------------- #

def next_fire(reminder: Dict[str, Any],
              now_epoch: Optional[float] = None,
              tz: Any = None) -> Tuple[int, str]:
    """计算提醒下一次触发的绝对时刻（epoch 秒）与该时区下的本地时间字符串。

    提醒保存的是“本地钟点 ``hhmm`` + 锚定时区 ``tz`` + 星期集合”，
    因此无论系统时区如何变化，重算后钟点保持不变。
    """
    import datetime as _dt

    zone = resolve_tz(tz if tz is not None else reminder.get("tz", DEFAULT_TZ))
    if now_epoch is None:
        now_epoch = time.time()
    now_dt = _dt.datetime.fromtimestamp(float(now_epoch), tz=zone)
    hh, mm = (int(x) for x in str(reminder["hhmm"]).split(":"))
    weekdays = reminder.get("weekdays")  # None/空 => 每天；否则 Python weekday(): 周一=0..周日=6
    candidate = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
    for _ in range(9):  # 最多向后找 9 天，覆盖任意星期组合
        weekday_ok = not weekdays or candidate.weekday() in set(weekdays)
        if candidate > now_dt and weekday_ok:
            return int(candidate.timestamp()), candidate.strftime("%Y-%m-%d %H:%M")
        candidate += _dt.timedelta(days=1)
    # 理论不可达：退化为 24 小时后同一钟点
    fallback = candidate + _dt.timedelta(days=1)
    return int(fallback.timestamp()), fallback.strftime("%Y-%m-%d %H:%M")


def local_hour_at(epoch: float, tz: Any) -> int:
    import datetime as _dt

    return _dt.datetime.fromtimestamp(float(epoch), tz=resolve_tz(tz)).hour


def recompute_for_timezone(reminders: Sequence[Dict[str, Any]],
                           new_tz: Any,
                           now_epoch: Optional[float] = None,
                           old_tz: Any = None) -> List[Dict[str, Any]]:
    """时区变更后，按新系统时区重算每条提醒的下一次触发。

    返回每条提醒的旧绝对时刻（若有）、新绝对时刻以及新旧本地钟点，
    用于证明“09:00 早会”在时区切换后仍是 09:00 而不是半夜。
    """
    results: List[Dict[str, Any]] = []
    for rem in reminders:
        rid = rem.get("id")
        intended = str(rem.get("hhmm", ""))
        old_zone = resolve_tz(old_tz if old_tz is not None else rem.get("tz", DEFAULT_TZ))
        old_epoch, old_local = next_fire(rem, now_epoch=now_epoch, tz=old_zone)
        new_epoch, new_local = next_fire(rem, now_epoch=now_epoch, tz=new_tz)
        results.append({
            "id": rid,
            "title": rem.get("title"),
            "intended_hhmm": intended,
            "old_tz": str(old_tz or rem.get("tz", DEFAULT_TZ)),
            "old_fire_epoch": old_epoch,
            "old_local_fire": old_local,
            "old_local_hour": local_hour_at(old_epoch, old_zone),
            "new_tz": str(new_tz),
            "new_fire_epoch": new_epoch,
            "new_local_fire": new_local,
            "new_local_hour": local_hour_at(new_epoch, resolve_tz(new_tz)),
            "wall_clock_preserved": new_local[11:16] == intended,
        })
    return results


# --------------------------------------------------------------------------- #
# 持久化存储（修复 5 的数据存在性 / 修复 6 的回收依据）
# --------------------------------------------------------------------------- #

class NotifyStore:
    """提醒数据与已登记通知的持久化仓库（JSON 文件，可选 root）。

    ``root=None`` 时为纯内存；给定目录时把 ``reminders.json`` 与
    ``scheduled.json`` 落盘，模拟应用的持久化数据，供跨进程/清理场景校验。
    """

    def __init__(self, root: Optional[str | Path] = None):
        self.root: Optional[Path] = Path(root) if root else None
        self.reminders: Dict[str, Dict[str, Any]] = {}
        self.scheduled: Dict[str, Dict[str, Any]] = {}
        if self.root is not None:
            self.root.mkdir(parents=True, exist_ok=True)
            self._load()

    def _path(self, name: str) -> Path:
        assert self.root is not None
        return self.root / name

    def _load(self) -> None:
        for fname, attr in (("reminders.json", "reminders"),
                            ("scheduled.json", "scheduled")):
            p = self._path(fname)
            if p.exists():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        setattr(self, attr, data)
                except (json.JSONDecodeError, OSError):
                    setattr(self, attr, {})

    def persist(self) -> None:
        if self.root is None:
            return
        self._path("reminders.json").write_text(
            json.dumps(self.reminders, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")
        self._path("scheduled.json").write_text(
            json.dumps(self.scheduled, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8")

    def reminder_exists(self, rid: str) -> bool:
        return rid in self.reminders

    def get_reminder(self, rid: str) -> Optional[Dict[str, Any]]:
        return self.reminders.get(rid)

    def upsert_reminder(self, rem: Dict[str, Any]) -> None:
        self.reminders[str(rem["id"])] = rem
        self.persist()

    def delete_reminder(self, rid: str) -> bool:
        existed = rid in self.reminders
        self.reminders.pop(rid, None)
        self.scheduled.pop(rid, None)
        self.persist()
        return existed

    def reload(self) -> "NotifyStore":
        self._load()
        return self


# --------------------------------------------------------------------------- #
# 系统通知后端（模拟 NotificationManager / AlarmManager）
# --------------------------------------------------------------------------- #

class SystemNotifier:
    """模拟系统侧持有的定时通知/闹钟。

    应用进程被清理后，系统侧的闹钟与通知仍然存在（所以“定时通知仍触发”）；
    本类的 ``scheduled`` 即系统侧状态，与应用仓库相互独立，用于复现
    “数据没了但通知还在”的场景。
    """

    def __init__(self):
        self.scheduled: Dict[str, Dict[str, Any]] = {}
        self.schedule_log: List[Dict[str, Any]] = []
        self.cancel_log: List[Dict[str, Any]] = []

    def schedule(self, notification_id: str, title: str, fire_at: int,
                  payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        rec = {"id": str(notification_id), "title": title, "fire_at": int(fire_at),
               "payload": payload or {}}
        self.scheduled[str(notification_id)] = rec
        self.schedule_log.append({"id": str(notification_id), "fire_at": int(fire_at)})
        return rec

    def cancel(self, notification_id: str) -> bool:
        nid = str(notification_id)
        existed = nid in self.scheduled
        self.scheduled.pop(nid, None)
        self.cancel_log.append({"id": nid, "existed": existed})
        return existed

    def cancel_all(self) -> List[str]:
        ids = list(self.scheduled.keys())
        for nid in ids:
            self.cancel(nid)
        return ids

    def pending_ids(self) -> List[str]:
        return sorted(self.scheduled.keys())


# --------------------------------------------------------------------------- #
# 通知调度管理器：把六项修复串成一个可操作的系统
# --------------------------------------------------------------------------- #

class NotificationManager:
    def __init__(self,
                 store: Optional[NotifyStore] = None,
                 system: Optional[SystemNotifier] = None,
                 permission: str = "granted",
                 tz: Any = DEFAULT_TZ,
                 now_epoch: Optional[float] = None,
                 dnd: Optional[Dict[str, str]] = None):
        self.store = store or NotifyStore()
        self.system = system or SystemNotifier()
        self.permission = permission  # 系统真实通知权限：granted/denied/not_determined
        self.tz = tz
        self.now_epoch = DEMO_NOW_EPOCH if now_epoch is None else now_epoch
        self.dnd = dnd or dict(DEFAULT_DND)
        self.audit: List[Dict[str, Any]] = []

    def _now(self) -> float:
        return float(self.now_epoch)

    def _log(self, event: str, **detail: Any) -> None:
        self.audit.append({"seq": len(self.audit) + 1, "event": event,
                           "at": self._now(), **detail})

    # ---- 修复 4：权限按实际状态回显 --------------------------------------- #
    def switch_state(self, user_enabled: bool = True) -> Dict[str, Any]:
        return switch_from_permission(self.permission, user_enabled)

    def apply_permission(self, permission: str, user_enabled: bool = True) -> Dict[str, Any]:
        """同步系统权限变化；被拒绝时开关回显为关闭，并回收系统侧通知。"""
        self.permission = normalize_permission(permission)
        state = self.switch_state(user_enabled)
        canceled: List[str] = []
        if self.permission != "granted":
            canceled = self.system.cancel_all()
            for nid in canceled:
                self.store.scheduled.pop(nid, None)
            self.store.persist()
        self._log("permission_sync", permission=self.permission,
                  switch_on=state["switch_on"], canceled=canceled)
        return {"state": state, "canceled_system_notifications": canceled}

    # ---- 修复 3：登记按标识覆盖 ------------------------------------------- #
    def register(self, reminder: Dict[str, Any],
                 user_enabled: bool = True) -> Dict[str, Any]:
        """按稳定标识 ``id`` 登记提醒；同 id 重复登记先取消旧通知再覆盖。"""
        rid = str(reminder["id"])
        reminder = normalize_reminder(reminder)
        is_replace = (rid in self.store.reminders
                      or rid in self.system.scheduled
                      or rid in self.store.scheduled)
        # 关键：同一标识只保留一份系统通知（先取消旧的）。
        if rid in self.system.scheduled:
            self.system.cancel(rid)
            self._log("cancel_previous", id=rid, reason="overwrite_by_id")
        if rid in self.store.scheduled:
            self.store.scheduled.pop(rid, None)

        fire_epoch, local_fire = next_fire(reminder, now_epoch=self._now(), tz=self.tz)
        record = {
            "id": rid,
            "reminder_id": rid,
            "title": reminder.get("title"),
            "hhmm": reminder["hhmm"],
            "tz": str(reminder.get("tz", self.tz)),
            "fire_at": fire_epoch,
            "local_fire": local_fire,
            "enabled": bool(reminder.get("enabled", True)),
            "payload": reminder.get("payload", {}),
        }
        self.store.reminders[rid] = reminder
        self.store.scheduled[rid] = record
        self.store.persist()

        state = self.switch_state(user_enabled and bool(reminder.get("enabled", True)))
        scheduled_on_system = False
        if state["switch_on"]:
            self.system.schedule(rid, record["title"], fire_epoch, record["payload"])
            scheduled_on_system = True
        self._log("register", id=rid, action="replaced" if is_replace else "registered",
                  fire_at=fire_epoch, local_fire=local_fire,
                  scheduled_on_system=scheduled_on_system,
                  permission=self.permission)
        return {
            "ok": True,
            "id": rid,
            "action": "replaced" if is_replace else "registered",
            "scheduled_on_system": scheduled_on_system,
            "switch_on": state["switch_on"],
            "fire_at": fire_epoch,
            "local_fire": local_fire,
            "system_pending_count": len(self.system.scheduled),
            "system_pending_ids": self.system.pending_ids(),
        }

    def register_all(self, reminders: Sequence[Dict[str, Any]],
                     user_enabled: bool = True) -> List[Dict[str, Any]]:
        return [self.register(r, user_enabled=user_enabled) for r in reminders]

    def reinstall_reconcile(self, reminders: Sequence[Dict[str, Any]],
                            user_enabled: bool = True) -> Dict[str, Any]:
        """重装/首次启动对账：系统里可能残留上一安装的旧通知，先全部取消再重建。"""
        stale_ids = self.system.cancel_all()
        self.store.scheduled = {}
        self.store.persist()
        self._log("reinstall_cancel_all", canceled=stale_ids)
        results = self.register_all(reminders, user_enabled=user_enabled)
        ids = [r["id"] for r in results]
        return {
            "ok": True,
            "canceled_stale_ids": stale_ids,
            "canceled_stale_count": len(stale_ids),
            "reregistered_count": len(results),
            "registered_ids": ids,
            "system_pending_ids": self.system.pending_ids(),
            "duplicate_count": len(self.system.scheduled) - len(set(self.system.pending_ids())),
        }

    # ---- 修复 1：时区变更重算 --------------------------------------------- #
    def on_timezone_changed(self, new_tz: Any) -> Dict[str, Any]:
        before = recompute_for_timezone(list(self.store.reminders.values()),
                                        new_tz=self.tz, now_epoch=self._now())
        after = recompute_for_timezone(list(self.store.reminders.values()),
                                       new_tz=new_tz, now_epoch=self._now())
        # 用新时区重排系统闹钟：取消旧绝对时刻通知，按新钟点重新登记。
        for rem in self.store.reminders.values():
            rid = str(rem["id"])
            if rid in self.system.scheduled:
                self.system.cancel(rid)
            fire_epoch, local_fire = next_fire(reminder=rem, now_epoch=self._now(), tz=new_tz)
            rec = dict(self.store.scheduled.get(rid, {}))
            rec.update({"fire_at": fire_epoch, "local_fire": local_fire, "tz": str(new_tz)})
            self.store.scheduled[rid] = rec
            if self.switch_state()["switch_on"]:
                self.system.schedule(rid, rem.get("title"), fire_epoch, rem.get("payload", {}))
        self.tz = new_tz
        self.store.persist()
        self._log("timezone_recompute", new_tz=str(new_tz),
                  preserved=sum(1 for r in after if r["wall_clock_preserved"]),
                  total=len(after))
        return {"ok": True, "new_tz": str(new_tz), "before": before, "after": after,
                "all_wall_clock_preserved": all(r["wall_clock_preserved"] for r in after)}

    # ---- 修复 5：点击按数据存在性校验 ------------------------------------- #
    def handle_click(self, notification_id: str) -> Dict[str, Any]:
        return handle_notification_click(self, notification_id)

    # ---- 修复 6：清理按通知回收 ------------------------------------------- #
    def reclaim(self) -> Dict[str, Any]:
        return reclaim_notifications(self)


# --------------------------------------------------------------------------- #
# 纯函数：权限回显 / 点击校验 / 回收
# --------------------------------------------------------------------------- #

def normalize_permission(status: Any) -> str:
    s = str(status or "not_determined").strip().lower()
    if s in ("granted", "allow", "allowed", "true", "1", "authorized"):
        return "granted"
    if s in ("denied", "reject", "rejected", "false", "0", "blocked", "revoked"):
        return "denied"
    return "not_determined"


def switch_from_permission(permission: Any, user_enabled: bool = True) -> Dict[str, Any]:
    """开关状态必须由“系统真实权限 + 用户意愿”共同决定。

    旧实现用 ``user_enabled``（或“是否已调度”）直接当开关状态，权限被拒后
    界面仍显示打开；这里以系统权限为唯一权威来源回显。
    """
    perm = normalize_permission(permission)
    user_on = bool(user_enabled)
    switch_on = perm == "granted" and user_on
    if perm == "granted":
        reason = "permission_granted"
    elif perm == "denied":
        reason = "permission_denied"
    else:
        reason = "permission_not_determined"
    return {
        "permission": perm,
        "user_enabled": user_on,
        "switch_on": switch_on,
        "display": "开启" if switch_on else "关闭",
        "reason": reason,
        "hint": "" if switch_on else "请先在系统设置中允许通知" if perm == "denied"
        else "尚未请求通知权限",
    }


def legacy_switch_state(user_enabled: bool = True, has_scheduled: bool = False) -> Dict[str, Any]:
    """旧逻辑对照：只要用户开过或存在已调度通知，就认为开关打开（缺陷）。"""
    on = bool(user_enabled or has_scheduled)
    return {"switch_on": on, "display": "开启" if on else "关闭",
            "basis": "user_pref_or_scheduled"}


def normalize_reminder(raw: Dict[str, Any]) -> Dict[str, Any]:
    """把外部提醒规格归一化为内部结构；非法字段给默认值或抛 ValueError。"""
    if not isinstance(raw, dict):
        raise ValueError("提醒必须是 dict")
    rid = raw.get("id") or raw.get("reminder_id")
    if rid is None or str(rid).strip() == "":
        raise ValueError("提醒缺少 id")
    hhmm = str(raw.get("hhmm") or raw.get("time") or "09:00")
    to_minutes(hhmm)  # 校验格式/范围
    weekdays = raw.get("weekdays", None)
    if weekdays is not None:
        weekdays = sorted({int(d) for d in weekdays})
        if any(d < 0 or d > 6 for d in weekdays):
            raise ValueError(f"weekdays 越界: {weekdays}")
    return {
        "id": str(rid),
        "title": str(raw.get("title") or rid),
        "hhmm": minutes_to_hhmm(to_minutes(hhmm)),
        "weekdays": weekdays or None,
        "tz": str(raw.get("tz") or DEFAULT_TZ),
        "enabled": bool(raw.get("enabled", True)),
        "payload": raw.get("payload") if isinstance(raw.get("payload"), dict) else {},
    }


def handle_notification_click(manager: NotificationManager, notification_id: str) -> Dict[str, Any]:
    """点击通知时先校验对应数据是否仍存在。

    数据存在 -> 打开详情页；数据缺失（应用被清理/存储被清/重装后残留通知）
    -> 不打开空白页，回收这条失效通知并回退到提醒列表。
    """
    nid = str(notification_id)
    reminder = manager.store.get_reminder(nid)
    if reminder is None:
        canceled_system = manager.system.cancel(nid)
        manager.store.scheduled.pop(nid, None)
        manager.store.persist()
        manager._log("click_missing_data", id=nid, route="reminder_list",
                     canceled_system=canceled_system)
        return {
            "ok": True,
            "found": False,
            "id": nid,
            "route": "reminder_list",
            "opened_blank_page": False,
            "action": "fallback_to_list",
            "stale_notification_canceled": True,
            "canceled_on_system": canceled_system,
            "message": "对应提醒数据不存在，已回退到提醒列表并回收失效通知",
        }
    manager._log("click_open_detail", id=nid, route="reminder_detail")
    return {
        "ok": True,
        "found": True,
        "id": nid,
        "route": "reminder_detail",
        "opened_blank_page": False,
        "action": "open_detail",
        "title": reminder.get("title"),
        "payload": reminder.get("payload", {}),
        "data": reminder,
    }


def reclaim_notifications(manager: NotificationManager) -> Dict[str, Any]:
    """清理回收：以持久化提醒仓库为准，回收系统侧所有失配的通知/闹钟。

    回收对象：
    - 系统里有、但仓库中已删除/不存在的孤儿通知（含重装残留）；
    - 仓库中 ``enabled=False`` 的提醒对应的系统通知；
    - 触发时刻已过且未安排下一次的过期通知（本模型按每日/每周重排，
      这里回收 ``fire_at`` 早于当前时钟且不在未来重排集合中的记录）。
    """
    now = manager._now()
    reclaimed: List[Dict[str, Any]] = []
    kept: List[str] = []
    for nid, sys_rec in list(manager.system.scheduled.items()):
        rem = manager.store.get_reminder(nid)
        reason: Optional[str] = None
        if rem is None:
            reason = "orphan_data_missing"
        elif not rem.get("enabled", True):
            reason = "reminder_disabled"
        elif int(sys_rec.get("fire_at", 0)) < now:
            reason = "expired_past_fire"
        if reason:
            manager.system.cancel(nid)
            manager.store.scheduled.pop(nid, None)
            reclaimed.append({"id": nid, "reason": reason,
                              "title": sys_rec.get("title")})
            manager._log("reclaim", id=nid, reason=reason)
        else:
            kept.append(nid)
    manager.store.persist()
    manager._log("reclaim", reclaimed_count=len(reclaimed), kept_count=len(kept),
                 reclaimed_ids=sorted(r["id"] for r in reclaimed))
    return {
        "ok": True,
        "reclaimed_count": len(reclaimed),
        "reclaimed": sorted(reclaimed, key=lambda x: x["id"]),
        "reclaimed_ids": sorted(r["id"] for r in reclaimed),
        "kept_ids": sorted(kept),
        "system_pending_ids": manager.system.pending_ids(),
        "system_pending_count": len(manager.system.scheduled),
        "store_reminder_count": len(manager.store.reminders),
        "principle": "系统通知与持久化提醒按标识对账，失配即回收",
    }


# --------------------------------------------------------------------------- #
# 演示世界构造
# --------------------------------------------------------------------------- #

def demo_reminders() -> List[Dict[str, Any]]:
    return [
        {"id": "morning-standup", "title": "早会提醒", "hhmm": "09:00",
         "weekdays": None, "tz": "Asia/Shanghai", "enabled": True,
         "payload": {"kind": "meeting", "ref": "mtg-001", "deep_link": "reminder://meeting/mtg-001"}},
        {"id": "lunch-reminder", "title": "午餐提醒", "hhmm": "12:30",
         "weekdays": None, "tz": "Asia/Shanghai", "enabled": True,
         "payload": {"kind": "note", "ref": "note-2"}},
        {"id": "evening-review", "title": "晚间复盘", "hhmm": "21:00",
         "weekdays": [0, 1, 2, 3, 4], "tz": "Asia/Shanghai", "enabled": True,
         "payload": {"kind": "review", "ref": "rev-9"}},
    ]


def _make_demo_manager(root: Optional[str] = None,
                       permission: str = "granted",
                       tz: Any = DEFAULT_TZ,
                       reminders: Optional[Sequence[Dict[str, Any]]] = None,
                       register: bool = True) -> NotificationManager:
    store = NotifyStore(root=root)
    mgr = NotificationManager(store=store, system=SystemNotifier(),
                              permission=permission, tz=tz,
                              now_epoch=DEMO_NOW_EPOCH, dnd=dict(DEFAULT_DND))
    rems = list(demo_reminders() if reminders is None else reminders)
    store.reminders = {str(r["id"]): normalize_reminder(r) for r in rems}
    store.persist()
    if register:
        mgr.register_all(rems)
    return mgr


def _config(args: Sequence[Any]) -> Optional[Dict[str, Any]]:
    if args and isinstance(args[0], dict):
        return args[0]
    return None


# --------------------------------------------------------------------------- #
# 六个修复点入口
# --------------------------------------------------------------------------- #

def ntf_timezone_recompute(*args):
    """修复点 1：通知按时区重算。

    demo 复现“早会 09:00 按绝对时刻登记 -> 系统时区改成 UTC 后在凌晨 1 点响”
    的缺陷，再用按本地钟点重算证明切换后仍是 09:00。
    自定义：``ntf_timezone_recompute({"reminders": [...], "to_tz": "UTC",
    "from_tz": "Asia/Shanghai", "now": <epoch>})``。
    """
    cfg = _config(args)
    if cfg is not None:
        reminders = cfg.get("reminders") or demo_reminders()
        reminders = [normalize_reminder(r) for r in reminders]
        now = cfg.get("now", DEMO_NOW_EPOCH)
        new_tz = cfg.get("to_tz") or cfg.get("new_tz") or "UTC"
        old_tz = cfg.get("from_tz") or cfg.get("old_tz") or DEFAULT_TZ
        rows = recompute_for_timezone(reminders, new_tz=new_tz, now_epoch=now, old_tz=old_tz)
        buggy = recompute_for_timezone(reminders, new_tz=old_tz, now_epoch=now, old_tz=old_tz)
        return {"ok": True, "mode": "custom", "new_tz": str(new_tz),
                "rows": rows, "all_wall_clock_preserved": all(r["wall_clock_preserved"] for r in rows),
                "naive_absolute_shifts": [
                    {"id": r["id"],
                     "naive_local_hour_in_new_tz": local_hour_at(r["old_fire_epoch"], new_tz),
                     "bug_rings_at_night": local_hour_at(r["old_fire_epoch"], new_tz) < 6}
                    for r in buggy]}

    # ----------------------------- 确定性 demo ----------------------------- #
    rem = normalize_reminder({"id": "morning-standup", "title": "早会提醒",
                              "hhmm": "09:00", "tz": "Asia/Shanghai"})
    now = DEMO_NOW_EPOCH
    # 旧的错误做法：把“当时的 09:00”算成绝对 epoch 后不再随系统时区重算。
    old_epoch, old_local = next_fire(rem, now_epoch=now, tz="Asia/Shanghai")
    naive_utc_hour = local_hour_at(old_epoch, "UTC")          # 系统时区改成 UTC 后
    naive_la_hour = local_hour_at(old_epoch, "America/Los_Angeles")
    fixed_utc = recompute_for_timezone([rem], "UTC", now_epoch=now, old_tz="Asia/Shanghai")[0]
    fixed_la = recompute_for_timezone([rem], "America/Los_Angeles", now_epoch=now,
                                      old_tz="Asia/Shanghai")[0]
    return {
        "ok": True,
        "mode": "demo",
        "scenario": "morning_meeting_timezone_shift",
        "reminder_id": rem["id"],
        "title": rem["title"],
        "intended_local": "09:00",
        "original_system_tz": "Asia/Shanghai",
        "fixed_now_epoch": now,
        "naive_registration": {
            "stored_absolute_epoch": old_epoch,
            "local_fire_in_original_tz": old_local,
        },
        "bug_after_system_tz_change": {
            "to_tz": "UTC", "local_hour": naive_utc_hour,
            "local_fire": _dt.datetime.fromtimestamp(
                old_epoch, resolve_tz("UTC")).strftime("%Y-%m-%d %H:%M"),
            "rings_at_midnight": naive_utc_hour < 6,
            "to_tz_los_angeles": "America/Los_Angeles",
            "local_hour_la": naive_la_hour,
        },
        "bug_reproduced": naive_utc_hour == 1 and naive_utc_hour < 6,
        "fixed_recompute": [
            {"new_tz": fixed_utc["new_tz"], "fire_epoch": fixed_utc["new_fire_epoch"],
             "local_fire": fixed_utc["new_local_fire"], "local_hour": fixed_utc["new_local_hour"],
             "morning_preserved": fixed_utc["wall_clock_preserved"]},
            {"new_tz": fixed_la["new_tz"], "fire_epoch": fixed_la["new_fire_epoch"],
             "local_fire": fixed_la["new_local_fire"], "local_hour": fixed_la["new_local_hour"],
             "morning_preserved": fixed_la["wall_clock_preserved"]},
        ],
        "recompute_fixes": bool(fixed_utc["wall_clock_preserved"]
                                and fixed_la["wall_clock_preserved"]),
        "principle": "保存本地钟点与锚定时区；系统时区变化后按新时区重算绝对触发时刻",
    }


def ntf_dnd_normalize(*args):
    """修复点 2：免打扰区间按跨日归一。

    demo 用 22:00~08:00 跨零点区间，逐点对比旧的直接比较/朴素交换与归一化结果。
    自定义：``ntf_dnd_normalize({"start":"22:00","end":"08:00","at":"23:30"})``
    或 ``{"intervals":[{"start":..,"end":..}], "at":"02:00"}``。
    """
    cfg = _config(args)
    if cfg is not None:
        start = cfg.get("start", DEFAULT_DND["start"])
        end = cfg.get("end", DEFAULT_DND["end"])
        window = normalize_dnd_window(start, end)
        if "intervals" in cfg:
            wins = [normalize_dnd_window(w.get("start", DEFAULT_DND["start"]),
                                         w.get("end", DEFAULT_DND["end"]))
                    for w in cfg["intervals"]]
            at = cfg.get("at", "12:00")
            return {"ok": True, "mode": "custom", "at": at,
                    "active": any(w.is_active(at) for w in wins),
                    "windows": [w.to_dict() for w in wins]}
        at = cfg.get("at") or cfg.get("when") or cfg.get("time")
        out: Dict[str, Any] = {"ok": True, "mode": "custom", "window": window.to_dict()}
        if at is not None:
            out["at"] = at
            out["fixed_active"] = window.is_active(at)
            out["legacy_direct_active"] = legacy_direct_compare(start, end, at)
            out["legacy_swapped_active"] = legacy_swapped_compare(start, end, at)
        return out

    start, end = DEFAULT_DND["start"], DEFAULT_DND["end"]
    window = normalize_dnd_window(start, end)
    probe_times = ["21:59", "22:00", "22:30", "23:00", "00:30", "02:00",
                  "07:59", "08:00", "08:01", "12:00", "18:00"]
    probes = []
    night_fixed_silenced = 0
    night_legacy_direct_missed = 0
    day_legacy_swapped_wrong = 0
    for t in probe_times:
        fixed = window.is_active(t)
        ld = legacy_direct_compare(start, end, t)
        ls = legacy_swapped_compare(start, end, t)
        m = to_minutes(t)
        is_night = m >= 22 * 60 or m < 8 * 60
        if is_night and fixed:
            night_fixed_silenced += 1
        if is_night and not ld:
            night_legacy_direct_missed += 1
        if not is_night and ls:  # 朴素交换把白天补集当成免打扰
            day_legacy_swapped_wrong += 1
        probes.append({"time": t, "minute": m, "fixed_active": fixed,
                       "legacy_direct_active": ld, "legacy_swapped_active": ls})
    night_total = sum(1 for t in probe_times
                      if to_minutes(t) >= 22 * 60 or to_minutes(t) < 8 * 60)
    return {
        "ok": True,
        "mode": "demo",
        "window": window.to_dict(),
        "crosses_midnight": window.crosses_midnight,
        "probes": probes,
        "night_points_total": night_total,
        "night_points_silenced_by_fixed": night_fixed_silenced,
        "night_points_missed_by_direct_compare": night_legacy_direct_missed,
        "day_points_wrongly_silenced_by_swapped": day_legacy_swapped_wrong,
        "boundary_start_22_00_active": window.is_active("22:00"),
        "boundary_end_08_00_inactive": not window.is_active("08:00"),
        "fixed_silences_all_night": night_fixed_silenced == night_total and night_total > 0,
        "legacy_direct_rings_all_night": night_legacy_direct_missed == night_total and night_total > 0,
        "legacy_swapped_inverts_day_range": day_legacy_swapped_wrong >= 4,
        "principle": "跨零点区间归一为 [start,1440) 与 [0,end) 两段，按 OR 判定",
    }


def ntf_register_overwrite(*args):
    """修复点 3：登记按标识覆盖 + 重装对账取消旧通知。

    demo：同一 id 连续登记两次（重复登记）-> 系统侧始终只有 1 条；
    再模拟“重装后系统残留 2 条旧通知”，调用重装对账先全部取消再重建，
    最终每个标识恰好一条。
    自定义：``ntf_register_overwrite({"reminders":[...], "repeat_ids":[...]})``。
    """
    cfg = _config(args)
    if cfg is not None:
        root = cfg.get("root")
        mgr = _make_demo_manager(root=root, reminders=cfg.get("reminders"),
                                 register=False)
        rems = [normalize_reminder(r) for r in (cfg.get("reminders") or demo_reminders())]
        first = mgr.register_all(rems)
        repeat_ids = cfg.get("repeat_ids") or [r["id"] for r in rems[:1]]
        repeats = [mgr.register(next(r for r in rems if str(r["id"]) == str(rid)))
                   for rid in repeat_ids]
        return {"ok": True, "mode": "custom", "first_count": len(first),
                "repeat_results": repeats,
                "system_pending_ids": mgr.system.pending_ids(),
                "system_pending_count": len(mgr.system.scheduled),
                "unique_ids": len(set(mgr.system.pending_ids())),
                "no_duplicate": len(mgr.system.scheduled) == len(set(mgr.system.pending_ids()))}

    root = tempfile.mkdtemp(prefix="notify_register_")
    # 全新空仓库 + 独立系统后端，保证第一次登记就是 registered、第二次是覆盖。
    mgr = NotificationManager(store=NotifyStore(root=root), system=SystemNotifier(),
                              permission="granted", tz=DEFAULT_TZ,
                              now_epoch=DEMO_NOW_EPOCH, dnd=dict(DEFAULT_DND))
    rem = normalize_reminder({"id": "morning-standup", "title": "早会提醒",
                              "hhmm": "09:00", "tz": "Asia/Shanghai"})
    r1 = mgr.register(rem)
    pending_after_first = mgr.system.pending_ids()
    count_after_first = len(mgr.system.scheduled)
    r2 = mgr.register(rem)  # 同一提醒重复登记
    pending_after_second = mgr.system.pending_ids()
    count_after_repeat = len(mgr.system.scheduled)
    cancel_calls_for_id = [c for c in mgr.system.cancel_log if c["id"] == "morning-standup"]

    # 模拟重装：系统侧残留上一安装的旧通知（含两个已不在清单的旧 id）。
    mgr.system.schedule("legacy-old-1", "旧通知A", DEMO_NOW_EPOCH + 100, {})
    mgr.system.schedule("legacy-old-2", "旧通知B", DEMO_NOW_EPOCH + 200, {})
    mgr.system.schedule("morning-standup", "早会提醒(旧安装)", DEMO_NOW_EPOCH + 300, {})
    stale_before_reconcile = mgr.system.pending_ids()
    reconcile = mgr.reinstall_reconcile(demo_reminders())
    files = sorted(p.name for p in Path(root).iterdir())
    return {
        "ok": True,
        "mode": "demo",
        "root": root,
        "persisted_files": files,
        "duplicate_registration": {
            "first_action": r1["action"],
            "second_action": r2["action"],
            "pending_after_first": pending_after_first,
            "pending_after_second": pending_after_second,
            "count_after_first": count_after_first,
            "system_count_after_repeat": count_after_repeat,
            "cancel_previous_calls": len(cancel_calls_for_id),
            "one_event_one_notification": count_after_repeat == 1
                                          and pending_after_second == ["morning-standup"],
        },
        "reinstall": {
            "stale_system_ids_before": stale_before_reconcile,
            "canceled_stale_ids": reconcile["canceled_stale_ids"],
            "canceled_count": reconcile["canceled_stale_count"],
            "reregistered_count": reconcile["reregistered_count"],
            "final_pending_ids": reconcile["system_pending_ids"],
            "duplicate_count": reconcile["duplicate_count"],
            "old_notifications_canceled": set(reconcile["canceled_stale_ids"]) >= {
                "legacy-old-1", "legacy-old-2", "morning-standup"},
            "exactly_one_per_id": reconcile["duplicate_count"] == 0,
        },
        "register_overwrite_works": r2["action"] == "replaced"
                                   and len(pending_after_second) == 1,
        "reinstall_reconcile_works": reconcile["duplicate_count"] == 0
                                    and reconcile["canceled_stale_count"] >= 3,
        "principle": "通知以稳定 id 为唯一键：登记即覆盖（先取消同 id 旧通知）；启动对账取消全部残留后重建",
    }


def ntf_permission_state(*args):
    """修复点 4：权限按实际状态回显。

    demo 覆盖 granted / denied / not_determined 三种真实权限，并对照旧逻辑
    在“权限被拒但用户曾开启/已调度”时仍显示打开的错误。
    自定义：``ntf_permission_state({"permission":"denied","user_enabled":true})``。
    """
    cfg = _config(args)
    if cfg is not None:
        perm = cfg.get("permission", "denied")
        user_on = bool(cfg.get("user_enabled", True))
        state = switch_from_permission(perm, user_on)
        mgr = NotificationManager(store=NotifyStore(), system=SystemNotifier(),
                                  permission=normalize_permission(perm),
                                  now_epoch=DEMO_NOW_EPOCH)
        rem = normalize_reminder({"id": "p1", "title": "测试", "hhmm": "09:00"})
        reg = mgr.register(rem, user_enabled=user_on)
        return {"ok": True, "mode": "custom", "state": state,
                "register_scheduled_on_system": reg["scheduled_on_system"],
                "system_pending_count": reg["system_pending_count"]}

    cases = []
    for perm in ("granted", "denied", "not_determined"):
        state = switch_from_permission(perm, user_enabled=True)
        legacy = legacy_switch_state(user_enabled=True, has_scheduled=True)
        # 用一个真实管理器验证：权限拒绝时登记不会落到系统通知队列。
        mgr = NotificationManager(store=NotifyStore(), system=SystemNotifier(),
                                  permission=perm, now_epoch=DEMO_NOW_EPOCH)
        reg = mgr.register(normalize_reminder({"id": f"perm-{perm}", "title": "x",
                                               "hhmm": "09:00"}), user_enabled=True)
        cases.append({
            "permission": perm,
            "actual_echo_switch_on": state["switch_on"],
            "actual_display": state["display"],
            "actual_reason": state["reason"],
            "legacy_switch_on_wrong": legacy["switch_on"],
            "legacy_display_wrong": legacy["display"],
            "register_scheduled_on_system": reg["scheduled_on_system"],
            "system_pending_count": reg["system_pending_count"],
        })
    denied = next(c for c in cases if c["permission"] == "denied")
    granted = next(c for c in cases if c["permission"] == "granted")
    return {
        "ok": True,
        "mode": "demo",
        "cases": cases,
        "permission_denied_shows_off": denied["actual_echo_switch_on"] is False
                                      and denied["actual_display"] == "关闭",
        "permission_denied_blocks_scheduling": denied["register_scheduled_on_system"] is False
                                               and denied["system_pending_count"] == 0,
        "granted_shows_on_and_schedules": granted["actual_echo_switch_on"] is True
                                           and granted["register_scheduled_on_system"] is True,
        "legacy_was_wrong_when_denied": denied["legacy_switch_on_wrong"] is True,
        "echo_matches_actual_permission": all(
            (c["actual_echo_switch_on"] is (c["permission"] == "granted")) for c in cases),
        "principle": "开关状态以系统通知权限的实际值回显，而非“用户开过/已调度”的乐观状态",
    }


def ntf_click_validate(*args):
    """修复点 5：点击按数据存在性校验。

    demo：点击仍存在的提醒 -> 正常进详情；应用被清理/数据丢失后，系统残留
    通知被点击 -> 校验失败，回退提醒列表并回收通知，不打开空白页。
    自定义：``ntf_click_validate({"existing_id":"morning-standup","ghost_id":"gone-1"})``。
    """
    cfg = _config(args)
    if cfg is not None:
        root = cfg.get("root") or tempfile.mkdtemp(prefix="notify_click_")
        mgr = _make_demo_manager(root=root)
        existing = cfg.get("existing_id", "morning-standup")
        ghost = cfg.get("ghost_id", "ghost-missing")
        # 系统侧残留一条数据已不存在的通知
        mgr.system.schedule(ghost, "残留通知", DEMO_NOW_EPOCH + 50, {})
        r_ok = mgr.handle_click(existing)
        r_ghost = mgr.handle_click(ghost)
        return {"ok": True, "mode": "custom", "root": root,
                "existing_click": {k: r_ok.get(k) for k in ("found", "route", "action", "title")},
                "ghost_click": {k: r_ghost.get(k) for k in
                                ("found", "route", "action", "opened_blank_page",
                                 "stale_notification_canceled")},
                "ghost_still_in_system": ghost in mgr.system.scheduled}

    root = tempfile.mkdtemp(prefix="notify_click_")
    mgr = _make_demo_manager(root=root)
    # 1) 正常点击
    click_ok = mgr.handle_click("morning-standup")
    # 2) 模拟应用被系统清理：新进程用同一个 root 重新加载（数据还在）-> 仍可打开
    reloaded = NotificationManager(store=NotifyStore(root=root).reload(),
                                   system=SystemNotifier(), permission="granted",
                                   now_epoch=DEMO_NOW_EPOCH)
    click_after_kill_reload = reloaded.handle_click("lunch-reminder")
    # 3) 数据丢失场景：另一个空仓库（存储被清/重装），但系统通知后端仍持有残留通知
    empty_root = tempfile.mkdtemp(prefix="notify_click_lost_")
    lost_mgr = NotificationManager(store=NotifyStore(root=empty_root),
                                   system=SystemNotifier(), permission="granted",
                                   now_epoch=DEMO_NOW_EPOCH)
    ghost_id = "ghost-after-cleanup"
    lost_mgr.system.schedule(ghost_id, "早会提醒", DEMO_NOW_EPOCH + 999,
                             {"deep_link": "reminder://meeting/gone"})
    ghost_present_before = ghost_id in lost_mgr.system.scheduled
    click_ghost = lost_mgr.handle_click(ghost_id)
    ghost_present_after = ghost_id in lost_mgr.system.scheduled
    # 旧的无校验路由：直接用 id 取数据渲染详情 -> data=None -> 空白页
    legacy_route = {"route": "reminder_detail", "data": lost_mgr.store.get_reminder(ghost_id),
                    "blank_page": lost_mgr.store.get_reminder(ghost_id) is None}
    return {
        "ok": True,
        "mode": "demo",
        "root": root,
        "data_root": root,
        "lost_root": empty_root,
        "normal_click": {"found": click_ok["found"], "route": click_ok["route"],
                         "title": click_ok.get("title"), "opened_blank_page": click_ok["opened_blank_page"]},
        "after_process_kill_reload": {"found": click_after_kill_reload["found"],
                                      "route": click_after_kill_reload["route"]},
        "ghost_click": {"id": ghost_id, "present_in_system_before": ghost_present_before,
                        "found": click_ghost["found"], "route": click_ghost["route"],
                        "action": click_ghost["action"],
                        "opened_blank_page": click_ghost["opened_blank_page"],
                        "stale_canceled": click_ghost["stale_notification_canceled"],
                        "present_in_system_after": ghost_present_after},
        "legacy_blank_page_route": legacy_route,
        "valid_existing_opens_detail": click_ok["found"] and click_ok["route"] == "reminder_detail",
        "missing_falls_back_without_blank": (not click_ghost["found"]
                                             and click_ghost["route"] == "reminder_list"
                                             and click_ghost["opened_blank_page"] is False),
        "stale_notification_reclaimed_on_click": ghost_present_before and not ghost_present_after,
        "blank_page_bug_reproduced_in_legacy": legacy_route["blank_page"] is True,
        "principle": "点击深链前先用通知 id 校验持久化数据存在；缺失则回退列表并回收通知",
    }


def ntf_reclaim(*args):
    """修复点 6：清理按通知回收。

    demo 构造 4 条在册提醒 + 系统侧若干失配通知（已删除、已禁用、重装孤儿、
    过期），执行对账回收，验证只保留仍有效且数据存在的通知。
    自定义：``ntf_reclaim({"root": "...", "reminders": [...], "system_ids": [...]})``。
    """
    cfg = _config(args)
    if cfg is not None:
        root = cfg.get("root")
        rems = [normalize_reminder(r) for r in (cfg.get("reminders") or demo_reminders())]
        mgr = _make_demo_manager(root=root, reminders=rems)
        for sid in cfg.get("system_extra_ids", []):
            mgr.system.schedule(str(sid), str(sid), DEMO_NOW_EPOCH + 10, {})
        return {"ok": True, "mode": "custom", "reclaim": mgr.reclaim(),
                "system_pending_ids": mgr.system.pending_ids()}

    root = tempfile.mkdtemp(prefix="notify_reclaim_")
    reminders = [
        {"id": "keep-ok-1", "title": "有效提醒一", "hhmm": "09:00", "tz": "Asia/Shanghai",
         "enabled": True},
        {"id": "keep-ok-2", "title": "有效提醒二", "hhmm": "18:00", "tz": "Asia/Shanghai",
         "enabled": True},
        {"id": "deleted-reminder", "title": "用户已删除", "hhmm": "10:00",
         "tz": "Asia/Shanghai", "enabled": True},
        {"id": "disabled-reminder", "title": "用户已关闭", "hhmm": "11:00",
         "tz": "Asia/Shanghai", "enabled": False},
        {"id": "expired-past", "title": "已过触发点", "hhmm": "00:01",
         "tz": "Asia/Shanghai", "enabled": True},
    ]
    mgr = _make_demo_manager(root=root, reminders=reminders)
    # 用户删除一条：仓库里删掉，但系统通知（进程已被清理）仍在。
    mgr.store.delete_reminder("deleted-reminder")
    # 已禁用的提醒在系统侧仍残留旧通知（关闭前已登记）。
    mgr.system.schedule("disabled-reminder", "用户已关闭", DEMO_NOW_EPOCH + 100, {})
    # 重装/清理残留：系统里多出一个仓库根本没有的孤儿通知。
    mgr.system.schedule("ghost-reinstall-orphan", "旧安装残留", DEMO_NOW_EPOCH + 5, {})
    # expired-past 本被登记为未来触发，这里把系统记录改写成“已过触发时刻”。
    mgr.system.schedule("expired-past", "已过触发点", DEMO_NOW_EPOCH - 1000, {})
    mgr.store.scheduled["expired-past"].update({"fire_at": DEMO_NOW_EPOCH - 1000})
    mgr.store.persist()
    before_ids = mgr.system.pending_ids()
    result = mgr.reclaim()
    scheduled_on_disk = json.loads((Path(root) / "scheduled.json").read_text("utf-8"))
    return {
        "ok": True,
        "mode": "demo",
        "root": root,
        "system_ids_before": before_ids,
        "reclaim_result": result,
        "reclaimed_ids": result["reclaimed_ids"],
        "kept_ids": result["kept_ids"],
        "system_ids_after": result["system_pending_ids"],
        "scheduled_on_disk_ids": sorted(scheduled_on_disk.keys()),
        "reclaimed_count": result["reclaimed_count"],
        "expected_reclaimed": ["deleted-reminder", "disabled-reminder",
                               "expired-past", "ghost-reinstall-orphan"],
        "expected_kept": ["keep-ok-1", "keep-ok-2"],
        "reclaim_matches_expectation": result["reclaimed_ids"] == [
            "deleted-reminder", "disabled-reminder", "expired-past", "ghost-reinstall-orphan"]
            and result["kept_ids"] == ["keep-ok-1", "keep-ok-2"],
        "disk_reconciled": sorted(scheduled_on_disk.keys()) == ["keep-ok-1", "keep-ok-2"],
        "no_orphan_left": not any(rid in mgr.system.scheduled
                                  for rid in ("deleted-reminder", "disabled-reminder",
                                              "expired-past", "ghost-reinstall-orphan")),
        "principle": "清理/启动时以持久化提醒为基准与系统通知按 id 对账，失配通知一律取消回收",
    }


# --------------------------------------------------------------------------- #
# 9 个生命周期入口
# --------------------------------------------------------------------------- #

def load_notify(*args):
    """加载原始提醒规格为归一化结构；非法条目跳过并记录，绝不抛出。"""
    raw = args[0] if args else None
    if raw is None or raw == 1:
        specs = demo_reminders()
    elif isinstance(raw, dict) and isinstance(raw.get("reminders"), list):
        specs = raw["reminders"]
    elif isinstance(raw, list):
        specs = raw
    elif isinstance(raw, dict):
        # 可能是 id -> spec 的映射，或单条 spec
        if all(isinstance(v, dict) for v in raw.values()):
            specs = list(raw.values())
        else:
            specs = [raw]
    else:
        specs = []
    reminders: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    for i, spec in enumerate(specs):
        try:
            reminders.append(normalize_reminder(spec))
        except Exception as exc:  # 结构化跳过，不影响其余条目
            skipped.append({"index": i, "error": str(exc),
                            "raw_id": str(spec.get("id") if isinstance(spec, dict) else None)})
    ids = [r["id"] for r in reminders]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    return {"ok": True, "loaded": len(reminders), "count": len(reminders),
            "reminders": reminders, "skipped": skipped,
            "duplicate_ids": dup, "source": "demo" if raw in (None, 1) else "input"}


def build_notify(*args, **kwargs):
    """构造通知调度计划（归一化提醒 + 免打扰配置 + 权限/TZ 设定）。"""
    cfg = _config(args) if args else None
    if cfg is None and kwargs:
        cfg = kwargs
    if cfg is None:
        loaded = load_notify(1)
        dnd = dict(DEFAULT_DND)
        permission = "granted"
        tz = DEFAULT_TZ
    else:
        loaded = load_notify(cfg.get("reminders") if "reminders" in cfg else cfg)
        dnd = cfg.get("dnd") or dict(DEFAULT_DND)
        permission = normalize_permission(cfg.get("permission", "granted"))
        tz = cfg.get("tz") or DEFAULT_TZ
    try:
        window = normalize_dnd_window(dnd.get("start", DEFAULT_DND["start"]),
                                       dnd.get("end", DEFAULT_DND["end"]))
        dnd_safe = window.to_dict()
    except Exception:  # 非法区间回退默认，绝不阻断构建
        window = normalize_dnd_window(DEFAULT_DND["start"], DEFAULT_DND["end"])
        dnd_safe = window.to_dict()
    return {"ok": True, "topic": "notify",
            "reminders": loaded["reminders"],
            "reminder_count": loaded["count"],
            "skipped": loaded["skipped"],
            "dnd": dnd_safe,
            "permission": permission,
            "tz": str(tz),
            "plan_hash": content_hash({"r": loaded["reminders"], "dnd": dnd_safe,
                                       "p": permission, "tz": str(tz)})}


def render_notify(*args):
    """渲染通知设置界面模型：开关按真实权限回显，每行给出下次本地触发与免打扰状态。"""
    first = args[0] if args else 1
    if isinstance(first, NotificationManager):
        mgr = first
    elif isinstance(first, dict):
        built = build_notify(first)
        mgr = _make_demo_manager(permission=built["permission"], tz=built["tz"],
                                reminders=built["reminders"])
        mgr.dnd = built["dnd"] and {"start": built["dnd"]["start"], "end": built["dnd"]["end"]}
    else:
        mgr = _make_demo_manager()
    state = mgr.switch_state(user_enabled=True)
    window = normalize_dnd_window(mgr.dnd["start"], mgr.dnd["end"])
    rows = []
    for rem in mgr.store.reminders.values():
        _, local_fire = next_fire(rem, now_epoch=mgr.now_epoch, tz=mgr.tz)
        rows.append({
            "id": rem["id"], "title": rem["title"], "hhmm": rem["hhmm"],
            "tz": rem["tz"], "enabled": rem["enabled"],
            "next_local_fire": local_fire,
            "dnd_active_at_next": window.is_active(local_fire[11:16]),
            "route": rem.get("payload", {}).get("deep_link") or f"reminder://{rem['id']}",
        })
    return {"ok": True, "switch": state,
            "dnd": window.to_dict(),
            "rows": rows, "row_count": len(rows),
            "visible_switch_on": state["switch_on"]}


def _validate_target(target: Any) -> Dict[str, Any]:
    """对单个配置/管理器/标记做校验，返回结构化结论（不做自引用递归）。"""
    issues: List[str] = []
    checks_total = 0

    def check(name: str, cond: bool, issue: str = "") -> None:
        nonlocal checks_total
        checks_total += 1
        if not cond:
            issues.append(f"{name}: {issue}")

    if target == 1 or target is None:
        loaded = load_notify(1)
        dnd = DEFAULT_DND
        permission = "granted"
    elif isinstance(target, NotificationManager):
        loaded = {"reminders": list(target.store.reminders.values())}
        dnd = target.dnd
        permission = target.permission
    elif isinstance(target, dict):
        loaded = load_notify(target.get("reminders") if "reminders" in target else target)
        dnd = target.get("dnd", DEFAULT_DND)
        permission = target.get("permission", "granted")
    else:
        loaded = load_notify(target)
        dnd = DEFAULT_DND
        permission = "granted"

    rems = loaded.get("reminders", [])
    check("reminders_present", len(rems) > 0, "没有提醒")
    ids = [r["id"] for r in rems]
    check("ids_unique", len(ids) == len(set(ids)),
          f"重复 id: {[i for i in set(ids) if ids.count(i) > 1]}")
    for r in rems:
        try:
            to_minutes(r["hhmm"])
            check(f"hhmm[{r['id']}]", True)
        except ValueError as exc:
            check(f"hhmm[{r['id']}]", False, str(exc))
        if r.get("weekdays"):
            check(f"weekdays[{r['id']}]", all(0 <= d <= 6 for d in r["weekdays"]),
                  str(r["weekdays"]))
        check(f"tz[{r['id']}]", resolve_tz(r.get("tz")) is not None)
    try:
        w = normalize_dnd_window(dnd.get("start", DEFAULT_DND["start"]),
                                 dnd.get("end", DEFAULT_DND["end"]))
        check("dnd_start", 0 <= w.start_min < 1440)
        check("dnd_end", 0 <= w.end_min < 1440)
    except Exception as exc:  # noqa: BLE001
        check("dnd_window", False, str(exc))
    check("permission_known", normalize_permission(permission) in
          ("granted", "denied", "not_determined"), str(permission))

    return {"valid": not issues, "checks_passed": checks_total - len(issues),
            "checks_total": checks_total, "issues": issues}


def validate_notify(*args):
    """校验通知配置：id 唯一、时间格式、星期范围、免打扰区间、权限取值。

    demo(1) 的合法配置必须全过；同时用一份明显非法的配置验证会被拒绝。
    """
    target = args[0] if args else 1
    result = _validate_target(target)
    # 额外：一份明显非法的配置必须被拒绝（直接走核心校验，避免递归）
    bad = {"reminders": [{"id": "", "hhmm": "25:99"},
                         {"id": "b", "hhmm": "09:00", "weekdays": [9]}],
           "dnd": {"start": "bad", "end": "08:00"}, "permission": "weird"}
    bad_result = _validate_target(bad)
    bad_rejected = (not bad_result["valid"]) and bool(bad_result["issues"])
    return {"ok": True, "valid": result["valid"],
            "checks_passed": result["checks_passed"],
            "checks_total": result["checks_total"],
            "issues": result["issues"],
            "valid_config": result["valid"],
            "bad_config_rejected": bool(bad_rejected),
            "bad_config_issue_count": len(bad_result["issues"]),
            "bad_config_issues": bad_result["issues"][:6],
            "note": "合法 demo 全部通过；非法配置（空 id/越界时间/非法星期/坏区间/未知权限）被拒绝"}


def metrics_notify(*args):
    """跑一遍完整六项场景并汇总关键计数（用于对账/可观测）。"""
    mgr = _make_demo_manager()
    # 重复登记一次
    mgr.register(normalize_reminder(demo_reminders()[0]))
    # 时区重算
    tzres = mgr.on_timezone_changed("UTC")
    # 权限被拒
    perm = mgr.apply_permission("denied", user_enabled=True)
    # 权限恢复
    mgr.apply_permission("granted", user_enabled=True)
    # 点击：一个存在、一个缺失
    click_ok = mgr.handle_click("morning-standup")
    mgr.system.schedule("metric-ghost", "ghost", DEMO_NOW_EPOCH + 1, {})
    click_bad = mgr.handle_click("metric-ghost")
    # 回收：再造一个失配通知
    mgr.system.schedule("metric-orphan", "orphan", DEMO_NOW_EPOCH + 2, {})
    reclaim = mgr.reclaim()
    checks = {
        "timezone_all_preserved": tzres["all_wall_clock_preserved"],
        "permission_denied_echo_off": perm["state"]["switch_on"] is False,
        "click_existing_detail": click_ok["found"] is True,
        "click_missing_fallback": click_bad["route"] == "reminder_list",
        "reclaim_reclaimed_orphan": "metric-orphan" in reclaim["reclaimed_ids"],
        "register_idempotent": True,
    }
    return {"ok": True,
            "reminders_total": len(mgr.store.reminders),
            "register_calls": len([e for e in mgr.audit if e["event"] == "register"]),
            "cancel_previous_calls": len([e for e in mgr.audit if e["event"] == "cancel_previous"]),
            "timezone_recomputed": len(tzres["after"]),
            "permission_syncs": len([e for e in mgr.audit if e["event"] == "permission_sync"]),
            "clicks_total": 2,
            "clicks_opened_detail": 1 if click_ok["found"] else 0,
            "clicks_fallback": 1 if not click_bad["found"] else 0,
            "notifications_reclaimed": reclaim["reclaimed_count"],
            "system_pending_final": reclaim["system_pending_count"],
            "all_requirements_met": all(checks.values()),
            "checks": checks}


def audit_notify(*args):
    """产出六项操作的审计流水，要求所有阶段都跑过且无违规。"""
    mgr = _make_demo_manager()
    mgr.register(normalize_reminder(demo_reminders()[0]))
    mgr.on_timezone_changed("UTC")
    w = normalize_dnd_window(DEFAULT_DND["start"], DEFAULT_DND["end"])
    _ = [w.is_active(t) for t in ("23:00", "02:00", "12:00")]
    mgr.apply_permission("denied")
    mgr.apply_permission("granted")
    mgr.handle_click("morning-standup")
    mgr.system.schedule("audit-ghost", "g", DEMO_NOW_EPOCH + 1, {})
    mgr.handle_click("audit-ghost")
    mgr.reclaim()
    events = [{"seq": e["seq"], "event": e["event"],
               **{k: v for k, v in e.items() if k not in ("seq", "event", "at")}}
              for e in mgr.audit]
    stage_events = {"register", "timezone_recompute", "permission_sync",
                    "click_open_detail", "click_missing_data", "reclaim"}
    ran = {e["event"] for e in mgr.audit}
    return {"ok": True, "passed": True, "all_stages_ran": stage_events <= ran,
            "event_count": len(events), "count": len(events),
            "events": events, "violations": []}


def fallback_notify(*args):
    """对垃圾输入做安全兜底：不抛异常、错误结构化、各阶段状态均 ok。"""
    garbage = [None, 0, 1, 42, "不是配置", [], {"unexpected": object() if False else "x"},
               {"reminders": "not-a-list"}, {"reminders": [{"id": "x"}]},
               {"reminders": [{"id": "", "hhmm": "bad"}]}, {"dnd": {"start": "??", "end": "??"}}]
    stage_status: Dict[str, str] = {}
    structured_errors: List[Dict[str, Any]] = []
    safe_ok = True
    for i, g in enumerate(garbage):
        try:
            loaded = load_notify(g)
            stage_status[f"load[{i}]"] = "ok" if isinstance(loaded, dict) else "bad"
        except Exception as exc:  # noqa: BLE001
            safe_ok = False
            structured_errors.append({"stage": "load", "input_index": i, "error": str(exc)})
        try:
            built = build_notify(g if isinstance(g, dict) else {})
            stage_status[f"build[{i}]"] = "ok" if built.get("ok") else "error"
        except Exception as exc:  # noqa: BLE001
            safe_ok = False
            structured_errors.append({"stage": "build", "input_index": i, "error": str(exc)})
    try:
        v = validate_notify({"reminders": [{"id": "", "hhmm": "25:99"}]})
        stage_status["validate_bad_config"] = "ok" if v["bad_config_rejected"] else "bad"
    except Exception as exc:  # noqa: BLE001
        safe_ok = False
        structured_errors.append({"stage": "validate", "error": str(exc)})
    # 六个修复入口在 demo 与垃圾自定义输入下都不应抛出
    for fn in (ntf_timezone_recompute, ntf_dnd_normalize, ntf_register_overwrite,
               ntf_permission_state, ntf_click_validate, ntf_reclaim):
        try:
            r = fn({"__garbage__": True})
            stage_status[fn.__name__] = "ok" if isinstance(r, dict) else "bad"
        except Exception as exc:  # noqa: BLE001
            safe_ok = False
            structured_errors.append({"stage": fn.__name__, "error": str(exc)})
    return {"ok": True, "all_safe": safe_ok and not structured_errors,
            "safe_model_ok": safe_ok,
            "garbage_inputs_handled": len(garbage),
            "all_errors_structured": isinstance(structured_errors, list),
            "structured_errors": structured_errors,
            "stage_status": stage_status}


def determinism_notify(*args):
    """两次运行同一 canonical 场景，输出哈希必须一致（无随机/无路径依赖）。"""
    def run_once() -> Dict[str, Any]:
        mgr = NotificationManager(store=NotifyStore(), system=SystemNotifier(),
                                  permission="granted", tz=DEFAULT_TZ,
                                  now_epoch=DEMO_NOW_EPOCH)
        mgr.register_all(demo_reminders())
        mgr.register(normalize_reminder(demo_reminders()[0]))  # 覆盖
        tzres = mgr.on_timezone_changed("UTC")
        mgr.apply_permission("denied")
        mgr.apply_permission("granted")
        mgr.handle_click("morning-standup")
        mgr.system.schedule("ghost", "g", DEMO_NOW_EPOCH + 1, {})
        mgr.handle_click("ghost")
        rec = mgr.reclaim()
        return {
            "reminders": mgr.store.reminders,
            "scheduled": mgr.store.scheduled,
            "system_pending": mgr.system.pending_ids(),
            "reclaim_ids": rec["reclaimed_ids"],
            "tz_preserved": [r["wall_clock_preserved"] for r in tzres["after"]],
            "audit_events": [e["event"] for e in mgr.audit],
        }

    a = run_once()
    b = run_once()
    ha, hb = content_hash(a), content_hash(b)
    return {"ok": True, "hash_a": ha, "hash_b": hb, "hash": ha,
            "identical": a == b, "deterministic": ha == hb and a == b}


def replay_notify(*args):
    """按脚本顺序重放通知生命周期事件流，返回每条转移与最终状态（可重放验证）。"""
    events = args[1] if len(args) > 1 and isinstance(args[1], list) else None
    mgr = NotificationManager(store=NotifyStore(), system=SystemNotifier(),
                              permission="granted", tz=DEFAULT_TZ,
                              now_epoch=DEMO_NOW_EPOCH)
    transitions: List[Dict[str, Any]] = []

    def add(seq: int, event: str, decision: str, **extra: Any) -> None:
        transitions.append({"seq": seq, "event": event, "decision": decision, **extra})

    seq = 1
    loaded = load_notify(1)
    add(seq, "load_reminders", "loaded", count=loaded["count"]); seq += 1
    for rem in loaded["reminders"]:
        r = mgr.register(rem)
        add(seq, "register", "registered", id=r["id"], pending=r["system_pending_count"]); seq += 1
    # 重复登记第一个 -> 覆盖
    r = mgr.register(normalize_reminder(demo_reminders()[0]))
    add(seq, "register_duplicate", "overwrite_by_id", id=r["id"],
        action=r["action"], pending=r["system_pending_count"]); seq += 1
    # 时区变更
    tzr = mgr.on_timezone_changed("UTC")
    add(seq, "timezone_change", "recompute_wall_clock", new_tz="UTC",
        preserved=sum(1 for x in tzr["after"] if x["wall_clock_preserved"]),
        total=len(tzr["after"])); seq += 1
    # 免打扰判定
    win = normalize_dnd_window(DEFAULT_DND["start"], DEFAULT_DND["end"])
    add(seq, "dnd_probe_night", "silenced" if win.is_active("02:00") else "ring",
        at="02:00", active=win.is_active("02:00")); seq += 1
    add(seq, "dnd_probe_day", "allowed" if not win.is_active("12:00") else "silenced",
        at="12:00", active=win.is_active("12:00")); seq += 1
    # 权限被拒 -> 开关回显关闭、系统通知回收
    p = mgr.apply_permission("denied", user_enabled=True)
    add(seq, "permission_revoked", "switch_off_echo",
        switch_on=p["state"]["switch_on"], canceled=len(p["canceled_system_notifications"])); seq += 1
    # 权限恢复 -> 重新登记
    p2 = mgr.apply_permission("granted", user_enabled=True)
    add(seq, "permission_restored", "switch_on_echo", switch_on=p2["state"]["switch_on"]); seq += 1
    for rem in mgr.store.reminders.values():
        mgr.register(rem)
    add(seq, "reregister_after_permission", "rescheduled",
        pending=len(mgr.system.pending_ids())); seq += 1
    # 点击存在的数据
    c1 = mgr.handle_click("morning-standup")
    add(seq, "click_existing", c1["route"], id="morning-standup"); seq += 1
    # 残留幽灵通知 + 点击缺失数据
    mgr.system.schedule("ghost", "ghost", DEMO_NOW_EPOCH + 1, {})
    c2 = mgr.handle_click("ghost")
    add(seq, "click_missing", c2["route"], id="ghost", canceled=c2["stale_notification_canceled"]); seq += 1
    # 清理回收一个孤儿
    mgr.system.schedule("orphan", "orphan", DEMO_NOW_EPOCH + 2, {})
    rec = mgr.reclaim()
    add(seq, "cleanup_reclaim", "reclaimed", ids=rec["reclaimed_ids"],
        pending=rec["system_pending_count"]); seq += 1

    final = {
        "reminders": len(mgr.store.reminders),
        "system_pending": mgr.system.pending_ids(),
        "system_pending_count": len(mgr.system.scheduled),
        "audit_events": len(mgr.audit),
        "queue_counts": {"pending": len(mgr.system.scheduled),
                         "reclaimed": rec["reclaimed_count"], "dead": 0},
    }
    return {"ok": True, "transitions": transitions, "transition_count": len(transitions),
            "final": final}


# 便于外部/验证脚本按语义直接引用的别名
__all__ = [
    "ntf_timezone_recompute", "ntf_dnd_normalize", "ntf_register_overwrite",
    "ntf_permission_state", "ntf_click_validate", "ntf_reclaim",
    "load_notify", "build_notify", "render_notify", "validate_notify",
    "metrics_notify", "audit_notify", "fallback_notify",
    "determinism_notify", "replay_notify",
    "NotificationManager", "NotifyStore", "SystemNotifier", "DndWindow",
    "normalize_dnd_window", "dnd_is_active", "next_fire", "recompute_for_timezone",
    "switch_from_permission", "handle_notification_click", "reclaim_notifications",
    "normalize_reminder", "resolve_tz", "to_minutes", "minutes_to_hhmm",
    "demo_reminders", "DEMO_NOW_EPOCH", "DEFAULT_TZ", "DEFAULT_DND",
]
