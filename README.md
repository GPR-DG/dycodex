# dycodex

抖音推荐页自动化与安卓多设备管理的桌面端源码。界面使用 PySide6 和本地 Web 资源，通过 ADB、uiautomator2 与设备交互。

## 运行

以 Windows 和 Python 3.12 为例，先安装 Android SDK Platform Tools，确保 `adb` 在 PATH 中，或在 `configs/default.json` 中设置 `adb_path`。连接已授权 USB 调试的安卓设备后，在项目根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe ui_main.py
```

## 主要文件

- `ui_main.py`、`ui_web/`：桌面入口、设备列表及任务配置界面。
- `master_scheduler.py`、`src/controller/master_controller.py`：多设备任务调度与资源管理。
- `src/controller/device_worker.py`：单设备页面观察、停留、滑动、点赞、收藏、评论及异常处理。
- `src/scroll_controller.py`：手势和文字输入。
- `configs/`：运行配置和分辨率配置。发布版已清空本机目录、设备标识和自定义文本。

本仓库仅包含桌面主程序及其依赖，不含测试、运行记录或旧版独立入口。界面中的配置选项不代表所有功能都已接入。第三方 Flowbite 资源的许可见 `ui_web/vendor/flowbite/LICENSE.md`。
