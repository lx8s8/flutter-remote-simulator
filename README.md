# Flutter Remote Simulator

Build locally and debug on a simulator running on another Mac.

在 Android Studio 里选择远端设备，通过 SSH 启动调试。支持 iOS 模拟器与已启动的 Android 模拟器。

## 快速开始

- 两台 Mac 安装 Python 3.9+。远端开启「远程登录」，本机能通过 SSH 别名连接。
- **iOS** 需要两台 Mac 安装 Xcode 和相同的 FVM Flutter 版本。远端装好 iOS Simulator runtime，项目已经配置 `.fvmrc`，并能在本机编译模拟器包。
- **Android** 需要两台 Mac 安装 Android SDK Platform-Tools。远端先启动要用的模拟器。

在本仓库目录执行安装和检查命令。

```sh
/usr/bin/python3 setup.py install --project ~/src/my-app --host my-mac
/usr/bin/python3 setup.py doctor --project ~/src/my-app
```

需要发现 Android 模拟器时，在安装命令末尾加 `--android`。

将 Android Studio 的 **Flutter SDK path** 设为安装命令输出的路径，然后重新打开项目。选中远端设备，点 **Debug**。对应的 SDK 路径是 Flutter 项目下的 `.fvm/remote-ios/sdk`，请将 `.fvm/remote-ios/` 加入项目的 Git 忽略列表。

### 雷电优先，Wi-Fi 备用

为同一台远端 Mac 和同一个账号配置两个免交互的 SSH 别名。用雷电别名作为 `--host`，Wi-Fi 别名作为 `--fallback-host`。

```sh
/usr/bin/python3 setup.py install --project ~/src/my-app --host my-mac-tb --fallback-host my-mac-wifi --android
```

设备服务会自动检测链路。Android 的 ADB 会重连到新链路，设备地址保持一致。iOS 当前的调试会话继续使用建立时的连接，断线后重新点 **Debug**，新会话会选当前可用的链路。Android 调试如果因 ADB 重连而停止，也可以重新启动。运行 `setup.py doctor` 可以查看当前选中的 SSH 别名。

## 日常使用

- **iOS** 在本机编译，远端安装和运行。设备列表默认显示已启动、用过或手动创建的设备。用 `--devices booted` 只看正在运行的设备，或用 `--devices all` 看全部。
- **Android** 的设备列表会随远端模拟器的启动和退出更新。转接器会读取远端回环地址上已启动的 ADB 服务，包括非默认端口。保持 Android Studio 的 Flutter 项目打开，构建、安装和调试走本机 ADB。
- SSH 可以走 Wi-Fi、有线网或雷电桥接。iOS 源码同步以 Git 跟踪文件为主，也包含常见源码目录下未忽略的新增文件。
- 运行 `/usr/bin/python3 setup.py install --help` 查看 flavor、Dart 编译参数和 FVM 缓存路径等选项。重新执行安装命令可更新设置。

iOS 集成在 Flutter 3.47.8 和 Xcode 27.2 上验证。每个项目可同时运行一个远端 iOS 调试会话。

### 连接新的 Android 模拟器

1. 在远端 Mac 启动模拟器，等它进入桌面。本机保持 Flutter 项目打开，等待设备列表更新。
2. 首次连接时，如果远端模拟器弹出「允许 USB 调试？」，点「允许」以授权本机 ADB。这是 ADB 的提示名称，通过 SSH 转发时也会显示。只在信任本机调试密钥且希望保留授权时，勾选「一律允许使用这台计算机进行调试」。
3. 在本机 Android Studio 的 Flutter 设备下拉菜单中选中模拟器，点 **Debug**。

## 卸载

停止远端调试，将 Flutter SDK path 改回项目的 `.fvm/flutter_sdk`，然后执行卸载命令。

```sh
/usr/bin/python3 setup.py uninstall --project ~/src/my-app
```

iOS 调试使用的远端缓存位于 `~/Library/Caches/flutter-remote-sim/`。
