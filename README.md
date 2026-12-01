# pairwise-mobile-inapp-update

## 领域

应用开发（移动端本地通知 / 提醒调度反馈修复）

## 本次 Feedback 任务：通知六项修复

用户反馈的六类通知缺陷与修复入口（均在 `mobile/notify.py`，纯标准库实现）：

| # | 缺陷现象 | 修复原则 | 入口函数（`f(1)` 跑确定性 demo） |
|---|---------|---------|--------------------------------|
| 1 | 通知按绝对时间登记，系统时区改变后早会提醒在半夜响 | 通知按时区重算（保存本地钟点+锚定时区，时区变更后重算绝对触发时刻） | `ntf_timezone_recompute` |
| 2 | 免打扰 22:00–08:00 跨零点，直接比较判断反了，整晚响 | 区间按跨日归一为 `[start,1440)` 与 `[0,end)` 两段，OR 判定 | `ntf_dnd_normalize` |
| 3 | 同一提醒重复登记、重装后旧通知未取消，一次事件响两次 | 登记按稳定标识 `id` 覆盖（先取消同 id 旧通知）；重装启动对账 `cancel_all` 后重建 | `ntf_register_overwrite` |
| 4 | 通知权限被拒，开关仍按“已调度/曾开启”显示打开 | 权限按系统实际状态回显（`granted` 才点亮；拒绝即关闭且不调度） | `ntf_permission_state` |
| 5 | 应用被清理后通知仍触发，点击找不到数据打开空白页 | 点击按数据存在性校验：缺失则回退提醒列表并回收失效通知 | `ntf_click_validate` |
| 6 | 应用被系统清理后残留通知无人回收 | 清理按通知回收：系统通知与持久化提醒按 id 对账，失配即取消 | `ntf_reclaim` |

另有 9 个生命周期入口：`load_notify` / `build_notify` / `render_notify` /
`validate_notify` / `metrics_notify` / `audit_notify` / `fallback_notify` /
`determinism_notify` / `replay_notify`。

核心可复用 API：`NotificationManager`、`NotifyStore`（JSON 落盘）、
`SystemNotifier`（模拟系统侧闹钟/通知）、`normalize_dnd_window`、
`next_fire` / `recompute_for_timezone`、`switch_from_permission`、
`handle_notification_click`、`reclaim_notifications`。

### 验证

```bash
python3 -m pytest -q                      # 全部契约 + notify 行为测试 + inappupd 深测
python3 -m pytest tests/test_notify.py -q # 通知六项修复 77 个用例
python3 -I checks/notify_behavior_check.py  # 纯标准库行为自检，ALL PASS / 退出码 0
```

`tests/test_notify.py` 覆盖：时区网格（UTC/东京/伦敦/纽约/偏移）钟点保持、
跨日免打扰逐分钟边界与旧逻辑对照、同 id 覆盖与重装对账、三种权限回显与
调度门控、点击存在性与跨进程落盘回读、四类回收原因、确定性哈希与 14 步重放。

## 仓库原有主题：应用内更新下载与安装回读

版本按语义比较、回调按持久化任务、安装按结果回读。

- `mobile/__init__.py`
- `mobile/inappupd.py`：15 个入口（6 个领域函数 `iap_semver` /
  `iap_task_persist` / `iap_install_readback` / `iap_patch_baseline` /
  `iap_credential_refresh` / `iap_fallback_available`，加 9 个
  `*_inappupd` 生命周期函数），全部实现为确定性 demo + 自定义 dict 路径。
- `tests/test_inappupd.py`：15 个参数化契约用例（每个入口 `f(1)` 非 None）。
- `tests/test_inappupd_deep.py`：in-app-update 六项行为的深度断言。
- `conftest.py`：把仓库根目录加入 `sys.path`。

## 目录

- `mobile/notify.py`：通知六项修复核心（本次 Feedback 主体）
- `mobile/inappupd.py`：仓库原有应用内更新 15 入口实现
- `tests/`：契约测试与两个主题的行为测试
- `checks/notify_behavior_check.py`：通知六项修复独立行为自检
- `artifacts/workspace.json`：作业平台工作区标记（勿删）

## 运行

```bash
python -m pytest -q
```
