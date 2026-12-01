# pairwise-mobile-inapp-update

## 领域

应用开发

## 主题

应用内更新下载与安装回读

## 说明

版本按语义比较、回调按持久化任务、安装按结果回读。

## 目录

- `mobile/__init__.py`
- `mobile/inappupd.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_inappupd.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
