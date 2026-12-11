# SITL Helper

在 **Windows** 上用 HID 手柄/遥控器（或键盘）当接收机，驱动 **INAV SITL**，
配合 **X-Plane 11** 做固定翼 HITL 仿真。

## 设计

```text
手柄/键盘 → hid2msp.py(50Hz MSP_SET_RAW_RC, TCP 5762) → INAV SITL(UART1-4 = TCP 5760-5763)
→ X-Plane HITL 插件(5761, 传感器↔控制↔OSD) → X-Plane 物理/画面
```

![系统架构](docs/architecture.png)

四个 UART 全部映射为本机 TCP 端口，每个端口同时只允许一个客户端：

| 端口 | UART | 客户端 | 用途 |
|---|---|---|---|
| 5760 | UART1 | INAV Configurator | MSP 配置 / CLI |
| 5761 | UART2 | INAV-X-Plane-HITL 插件 | 传感器输入 + 舵面输出 + OSD |
| 5762 | UART3 | `scripts/hid2msp.py`（本项目的桥） | MSP 接收机（RC 通道） |
| 5763 | UART4 | MSP DisplayPort | OSD 画布 |

桥与看板之间走**命名共享内存**（`SITLHelperBridgeState`，桥每帧写、看板零 I/O 读，
seqlock 防撕裂），`run/channels.json` 只作 5 Hz 兜底；输入源切换走
`run/input-mode.json` 命令文件，桥 0.5 s 轮询热切换，**改映射才需要重启桥**。

### 运行时序

50 Hz 一帧：读输入 → 合成 16 通道 → `MSP_SET_RAW_RC`；X-Plane 按帧率回传传感器，
飞控解算后回送舵面与 OSD。

![运行时序](docs/sequence.png)

### 启动时序

![启动时序](docs/startup.png)

> 关键经验：Cygwin 版 SITL 向已断开的 socket 写入会吃 SIGPIPE 直接死，
> 所以本项目**永不探测性连接 5760-5763**，端口状态一律解析 `netstat`。
> 更多血泪史见 [AGENTS.md](AGENTS.md)。

## 安装

1. **X-Plane 11/12**，并把 `3rdparty/INAV-X-Plane-HITL` 的 `64/win.xpl` 装到
   `Resources/plugins`（套件内已带，详见该目录说明）。
2. **INAV Configurator 10.0.0**（自带的 `inav_SITL.exe` 就是飞控本体，`sitlctl`
   自动探测）。
3. **Python 3.12+**；用手柄需要 `pygame`（`pip install pygame`，或解压到 `.deps\`）。
4. 首次使用跑一次映射向导（看板「设置向导」按钮，或 CLI）：

```cmd
sitlctl.cmd setup joystick     REM 有手柄：标定轴/方向/开关
sitlctl.cmd setup keyboard     REM 只用键盘：逐个动作绑键（支持组合键）
```

## 使用

```cmd
sitlctl.cmd start all        REM 启动 SITL + 桥
sitlctl.cmd status           REM 组件状态
sitlctl.cmd dashboard        REM 看板 http://127.0.0.1:7100/
sitlctl.cmd stop all
```

看板提供：架构实时状态、通道/摇杆实时值、输入源热切换（自动/手柄/键盘）、
映射编辑器、设置向导、配置方案管理、日志、自检、EEPROM 备份。

然后：X-Plane 载入飞机（HITL 插件自动连 5761）→ Configurator 连 5760 →
手柄 ARM（CH5 高位）→ 起飞。

## 通道布局

与 `config/INAV_SITL_MINIMAL_NODEFAULTS.txt` 的 aux 表一一对应：

| 通道 | 功能 | 来源 |
|---|---|---|
| CH1-4 | Roll / Pitch / Throttle / Yaw | 手柄摇杆或键盘方向键 |
| CH5 | **ARM 解锁**（高位） | 手柄开关 / `ctrl+a` |
| CH6 | NAV WP（高位开） | 手柄开关 / `7` |
| CH8 | 六段飞行模式 | 旋钮 / 键盘 `1`-`6` |

CH8 六档：1000 ANGLE · 1200 HORIZON · 1400 MANUAL · 1600 NAV CRUISE ·
1800 NAV POSHOLD · 2000 NAV RTH。自动起飞由 `feature FW_LAUNCH` 提供，不占通道。

## 目录

| 路径 | 内容 |
|---|---|
| `sitlctl.py` / `sitlctl.cmd` | 主 CLI（组件管理、状态、向导、eeprom、自检） |
| `scripts/hid2msp.py` | 桥：输入源三模式、通道合成、共享内存发布 |
| `scripts/keyboard_input.py` | Win32 全局键盘捕获、组合键、前台窗口限制 |
| `dashboard/` | Web 看板（标准库 HTTP + 原生 JS，无依赖） |
| `config/hid2msp_inav.json` | 唯一生效的键位/通道映射 |
| `config/INAV_SITL_MINIMAL_NODEFAULTS.txt` | SITL 的 CLI 源配置（Configurator diff all） |
| `docs/` | 架构/时序图、调研文档 |

## 排错速查

```cmd
sitlctl.cmd doctor           REM 全链路自检（二进制/插件/端口/配置）
sitlctl.cmd config check     REM 映射文件三重校验
```

- SITL 秒退：看 `logs/sitl.log` 退出码（`1`=正常停止，`0xD00`=SIGPIPE）
- 手柄掉了：auto 模式自动落键盘，插回自动切回（看板输入源灯红/绿可见）
- 详细排错与运维约束：[AGENTS.md](AGENTS.md)

## 参考

- [INAV](https://github.com/iNavFlight/inav) 10.0 · [INAV Configurator](https://github.com/iNavFlight/inav-configurator)
- [INAV-X-Plane-HITL](3rdparty/INAV-X-Plane-HITL/) 插件
- 调研与协议笔记：[docs/SOLUTION.md](docs/SOLUTION.md)
