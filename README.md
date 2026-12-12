# SITL Helper

在 **Windows** 上用 HID 手柄/遥控器（或键盘）当接收机，驱动 **INAV SITL**，
配合 **X-Plane 11** 做固定翼 HITL 仿真。

## 设计

```text
手柄/键盘 ──> hid2msp.py(50Hz MSP_SET_RAW_RC) ──> INAV SITL(TCP 5762)
X-Plane 物理/画面 <──> HITL 插件 <──> INAV SITL(TCP 5761：传感器上行，舵面/OSD 下行)
Configurator <──> INAV SITL(TCP 5760：MSP 配置/CLI)
```

![系统架构](docs/architecture.png)

四个 UART 全部映射为本机 TCP 端口，每个端口同时只允许一个客户端：

| 端口 | UART | 客户端 | 用途 |
|---|---|---|---|
| 5760 | UART1 | INAV Configurator | MSP 配置 / CLI |
| 5761 | UART2 | INAV-X-Plane-HITL 插件 | 传感器输入 + 舵面输出 + OSD |
| 5762 | UART3 | `scripts/hid2msp.py`（本项目的桥） | MSP 接收机（RC 通道） |
| 5763 | UART4 | MSP DisplayPort | OSD 画布 |

### 运行时序

50 Hz 一帧：读输入 → 合成 16 通道 → `MSP_SET_RAW_RC`；X-Plane 按帧率回传传感器，
飞控解算后回送舵面与 OSD。

![运行时序](docs/sequence.png)

### 启动时序

![启动时序](docs/startup.png)

## 安装

1. **X-Plane 11/12**，并把 [INAV-X-Plane-HITL](https://github.com/RomanLut/INAV-X-Plane-HITL)
   的 `64/win.xpl` 装到 `Resources/plugins`。
2. **INAV Configurator 10.0.0**（自带的 `inav_SITL.exe` 就是飞控本体，`sitlctl`
   自动探测）。
3. **Python 3.12+**；用手柄需要 `pygame`（`pip install pygame`，或解压到 `.deps\`）。
4. 首次使用跑一次映射向导（看板「设置向导」按钮，或 CLI）：

```cmd
sitlctl.cmd setup joystick     REM 有手柄：标定轴/方向/开关
sitlctl.cmd setup keyboard     REM 只用键盘：逐个动作绑键（支持组合键）
```

## 使用

### 每次飞行（非技术向，3 步）

1. 插好手柄，运行 `sitlctl.cmd dashboard`（可做成桌面快捷方式），
   浏览器打开 http://127.0.0.1:7100 ，在卡片上点 SITL「启动」和手柄桥「启动」，
   两张卡变绿即正常。
2. 启动 X-Plane 并载入飞机；看板架构图上 5761 连线亮起 = 仿真链路接通。
3. 拨 ARM 开关（CH5 高位），推油门起飞。

结束时退出 X-Plane，看板上点「停止」。哪里不对先点看板的「自检」。

### 命令行

```cmd
sitlctl.cmd start all        REM 启动 SITL + 桥
sitlctl.cmd status           REM 组件状态
sitlctl.cmd dashboard        REM 看板 http://127.0.0.1:7100/
sitlctl.cmd stop all
```

看板提供：架构实时状态、通道/摇杆实时值、输入源热切换（自动/手柄/键盘）、
映射编辑器、设置向导、配置方案管理、日志、自检、EEPROM 备份。

### 看板界面

架构图随 TCP 连接实时点亮；SITL / 桥 / X-Plane / 插件 / eeprom 状态卡，
输入源一键热切换，手柄/键盘设备灯（绿 = 在线，红 = 缺失）：

![看板：架构与状态](docs/dashboard-main.png)

双摇杆实时视图（Mode 2，点随杆动）、通道映射与实时值、
当前飞行模式高亮（ANGLE 行与「模式1」胶囊）：

![看板：通道与模式](docs/dashboard-channels.png)

映射设置向导（也可 `sitlctl.cmd setup joystick|keyboard`）：
手柄轴/开关分步采集、键盘逐键绑定，步骤可点击重做，写完自动校验并备份：

![看板：设置向导](docs/dashboard-wizard.png)

然后：X-Plane 载入飞机（HITL 插件自动连 5761）→ Configurator 连 5760 →
手柄 ARM（CH5 高位）→ 起飞。

## 通道布局

固定契约只有 6 个通道，其余一律空闲，需要时用向导「附加映射」自行命名绑定：

| 通道 | 功能 | 来源 |
|---|---|---|
| CH1-4 | Roll / Pitch / Throttle / Yaw | 手柄摇杆或键盘方向键 |
| CH5 | **ARM 解锁**（高位） | 手柄开关 / `ctrl+a` |
| CH8 | 六段飞行模式 | 旋钮或三档×两档混控 / 键盘 `1`-`6` |

CH8 各档的含义只由 INAV 的 aux 表决定，面板不预设模式名。当前
`config/INAV_SITL_MINIMAL_NODEFAULTS.txt` 的分配：1000 ANGLE · 1200 MANUAL ·
1400 NAV WP · 1600 NAV CRUISE · 1800 NAV POSHOLD · 2000 NAV RTH。
自动起飞由 `feature FW_LAUNCH` 提供，不占通道。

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
- [INAV-X-Plane-HITL](https://github.com/RomanLut/INAV-X-Plane-HITL) 插件
- 调研与协议笔记：[docs/SOLUTION.md](docs/SOLUTION.md)

## 开源协议

本项目以 [GPL-3.0](LICENSE) 协议开源。本项目依赖的第三方项目（INAV、INAV-X-Plane-HITL 等）遵循其各自的许可证。
