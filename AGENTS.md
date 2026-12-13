# AGENTS.md — SITL Helper 交接文档

> 写给后续接手的 agent：读完这份再动手。本项目教训大多是用崩溃换来的，遵守「关键约束」一节可以少走弯路。

## 1. 项目身份

- **SITL Helper**：在 Windows 上把 HID 手柄/键盘变成 INAV SITL 的 RC 输入，配合 X-Plane 11 做 HITL 固定翼仿真。
- 分支：`windows` 即主分支（GitHub 默认）；macOS 旧版归档在 `macos` 分支（文档 `docs/README-macos.md`，不要改）。
- 语言/运行时的坑：本机 `python` 是 `.venv` shim，会 re-exec 出子进程（pid 与启动 pid 不同）；shell 环境缺 `ProgramFiles` 变量，探测外部程序时已做 SystemDrive 回退。
- 提交信息用**英文**（仓库惯例）。

## 2. 架构一句话

手柄/键盘 → `scripts/hid2msp.py`（50Hz `MSP_SET_RAW_RC`，TCP 5762）→ INAV SITL（Cygwin 二进制，UART1-4 = 5760-5763）→ X-Plane HITL（5761）。`sitlctl.cmd` 是唯一 CLI 入口；`dashboard/` 是 Web 看板（标准库 HTTP + 原生 JS）。

## 3. 目录地图

| 路径 | 内容 |
|---|---|
| `sitlctl.py` / `sitlctl.cmd` | 主 CLI（~2700 行）。`hidctl.cmd` 是兼容壳，勿删 |
| `scripts/hid2msp.py` | 桥本体：输入源三模式（auto/hid/keyboard）、通道合成、StateWriter。开设备走 `open_hid_device()`：SDL 失败自动回退 SM001 原生后端 |
| `scripts/sm001_hid.py` | 富斯 SM001 特别适配：PhoenixRC 模式（VID_1781&PID_0898，厂商页 SDL 不可见，无 value/button caps，9 字节原始报告是唯一数据源）ctypes 直读。byte8 是 SWB/SWC **逐帧交错**（奇偶相位解复用+持帧确认抗丢帧）；专用后台线程阻塞 ReadFile（设备 90Hz > 桥 50Hz，轮询会丢帧导致两路身份互换）。**两路身份在每次打开句柄时是 50/50 硬币**（实测重启桥即翻面），配置无法固定——运行时对调走命令文件 `swap_2pos`（看板「SWB/SWC 对调」按钮，`request_swap()` 就地换 lane，不重启桥；实现是输出 lane 的 XOR 翻转，**不要**改成交换 `_streams`——两开关同电平时交换是 no-op，且值连续性自愈会把交换吞掉）。9 轴（axis 8 = byte 7 模式旋钮 VRA，0x04..0xFC）+ 4 合成按钮（A/B/SWA上/SWA下）。SWA 三档只有此模式可用；XTR/G3/APD 模式固件把 SWA 量化成 1bit |
| `scripts/keyboard_input.py` | Win32 全局键盘捕获，组合键、前台窗口限制；`ExtraKeys`=附加命名绑定（键盘键→空闲通道，手柄飞行时也生效） |
| `scripts/logpump.py` | 进程托管泵：时间戳日志、退出码、pidfile（内部组件） |
| `dashboard/server.py` + `static/` | 看板。API 全部以 `/api/` 开头；无框架无依赖 |
| `dashboard/wizard.py` | 看板内设置向导（手柄状态机读共享内存原始轴，不在看板进程开 SDL；键盘捕获用 Win32） |
| `dashboard/bridge_shm.py` | 共享内存读取端（server/wizard 共用），v1/v2/v3 布局兼容（v3：raw axes 8→12） |
| `config/hid2msp_inav.json` | 唯一生效的键位/通道映射（用户数据，未跟踪） |
| `config/profiles/` | 键位方案库（看板管理，已 gitignore） |
| `config/runtime/` | eeprom `plane.bin` + 各类自动备份（勿动） |
| `run/` | pid 文件、`channels.json`（桥→看板状态）、`input-mode.json`（看板→桥命令） |
| `logs/` | `sitl.log` / `bridge.log` / `sitlctl.log`，logpump 记录退出码 |
| `3rdparty/` | **本地参考目录，不入库**（整目录已 gitignore）。`INAV-X-Plane-HITL/`（X-Plane HITL 插件，运行时装它的 `64/win.xpl` 和 Surfwing 飞机）、`inav/`、`inav-configurator/`（纯源码参考）。缺失时按上游 GitHub 重新 clone；运行时真正依赖的只有 HITL 插件和 Configurator 自带的 `inav_SITL.exe` |

## 4. 常用命令

```cmd
sitlctl.cmd start|stop|restart [sitl|bridge|all]   REM 组件管理
sitlctl.cmd status [--json]                        REM 状态（看板后端就吃这个）
sitlctl.cmd setup joystick|keyboard                REM 映射向导（看板「设置向导」按钮是同一套逻辑的 UI 版）
sitlctl.cmd dashboard [--port 7100]                REM 看板（也可 python dashboard/server.py）
sitlctl.cmd doctor | config check | invert N --restart
sitlctl.cmd kill-strays                              REM 杀掉未托管的 inav_SITL.exe/桥残留（看板黄色横幅同款）
```

看板开发预览：`cd dashboard && npm run dev`（`npm run dev` = `python server.py`）。

## 5. 关键约束（血泪史，必读）

1. **永不向 SITL 的 TCP 端口（5760-5763）发起探测性连接**。Cygwin 版 SITL 向已断开的 socket 写入会吃 SIGPIPE 直接死（上游 master 至今未修；2026-12-13 复发过一次，诱因是 X-Plane/HITL 侧连上 5761 后进程秒死）。端口状态一律 `netstat -ano` 解析（`listening_ports()`）；等端口就绪只能用这种方式轮询（`wait_ports` 就是 netstat 实现）。connect 探测函数 `port_open` 已于 2026-12-13 从代码库删除，新增代码不得再引入（合法的例外只有真实协议会话：CLI 会话、`cmd_capture` 的临时独立实例）。
2. **退出码解读**（`logs/sitl.log`，Cygwin 编码 `信号<<8`）：`0x800`=SIGFPE（除零，2026-11 后未再现）、`0xD00`=SIGPIPE（2026-12-13 因 X-Plane/HITL 侧连上 5761 后秒死复发一次，见约束 1）、`1`=正常停止/手动终止，**不是崩溃**。
3. **所有子进程必须带 `CREATE_NO_WINDOW`**（hidctl/logpump/server 已全部落实）。服务器后台运行时没有控制台，漏一个用户桌面就会弹 shell 窗口。
4. **桥→看板快路径是命名共享内存**（`SITLHelperBridgeState`，seqlock，桥每帧写）；`run/channels.json` 降为 5Hz 兜底/调试。命令 `run/input-mode.json`（看板写，桥 0.5s 轮询）：`{"input": ...}` 热切换输入源，`{"swap_2pos": "<时间戳令牌>"}` SM001 两档开关车道对调（令牌去重，每条命令只生效一次；桥启动时把文件里已有令牌视为已消费，不重放启动前的过期请求）。改映射配置才需要重启桥。桥和看板之间不走 socket（桥是飞行关键单线程进程，不引入网络面）。
5. **配置保存三重校验**：JSON 语法 → 语义白名单（轴 kind、multi values、15 个必需键盘动作）→ 子进程真实 `hid2msp.load_config`。保存前自动备份到 `config/runtime/hid2msp-backups/`。nav_wp 已从必需动作降为可选（走 extras 附加绑定），但仍是已知动作：旧配置里保留 nav_wp 绑定时校验和运行都正常。
6. **`config/INAV_SITL_MINIMAL_NODEFAULTS.txt` 是用户手动维护的**（Configurator diff all 同步），不要替他提交；他可能长期保持未提交状态。
7. **`https%3a%2f%2f...` 目录是 Cygwin 安装缓存残留**，不是项目文件（已 gitignore），不要提交、也不要当源码读。
8. **7100 端口双绑定**：Kimi 预览托管可能自己也起 `server.py`（`SO_REUSEADDR` 允许多个 LISTENING），页面行为怪异时先 `netstat -ano | findstr :7100` 查有几个监听 pid、各是什么时候的代码。
9. **pidfile 防伪**：`run/<component>.pid` 第二行是进程创建时间戳，识别进程前必须比对（pid 复用误杀过一次）。
10. 看板服务器若是开发中临时起的，交付前确认归属：用户在用时保持运行并说明；否则停掉（Kimi 托管预览的生命周期由客户端负责）。
11. **CH8 六段模式有两种来源**（向导里二选一）：模式旋钮（axis kind=multi 6 档），或三档 × 两档开关混控。混控的 combine 直读原始输入（`combine{channel:8, a_axis:5, b_button:1, a_levels:3, b_levels:2}`），不占用中间通道（2026-12-12 起；旧的 `a:7, b:9` 中间通道形式仍兼容）。索引是 b 粗位：SWA 扫 1-2-3（两档低）/ 4-5-6（两档高）。模式 1-6 的含义只由 INAV 配置决定，面板/向导一律不显示预设模式名。
12. **附加绑定（extras）**：`config.extras[] = {name, key, channel, low, high, toggle}`，键盘键→任意空闲通道，手柄/键盘输入源下都生效（`ExtraKeys.apply` 在帧合成后叠加）；通道所有权唯一（与 axes/buttons/combine/constants 冲突时 config check 报错）。手柄侧命名用 axes[]/buttons[] 的可选 `name` 字段（仅显示）。通道表/模式卡的数据来自 `/api/config`（含 `ch8` 描述）与 `/api/channels`（SHM raw_axes/raw_buttons）。
13. **术语：armed = 解锁（可飞），disarmed = 上锁**，不要写反。**armed 时固件拒绝 MSP_EEPROM_WRITE 和 MSP_REBOOT**（`fc_msp.c` 的 ARMED 保护，写 eeprom 会 suspendRxSignal）——Configurator 的 Save and Reboot 静默失败、OSD 不闪，先上锁再保存。未 armed 时 SITL 重启走 `execvp` 原地重 exec（pid 不变），日志出现 `[SYSTEM] Reset`。

## 6. 运行模型（稳态全飞）

进程：logpump(sitl) + inav_SITL.exe + logpump(bridge) + hid2msp.py + dashboard server.py（+ 外部 X-Plane / Configurator）。线程：桥和泵全部单线程；看板主线程 + 每连接一线程（ThreadingHTTPServer）。另有短命进程：状态轮询每 2.5s 一个 `sitlctl status --json` + 两个 netstat。

## 7. 测试与验证

- 无测试套件；验证靠 `sitlctl doctor`、`config check` 和实际跑通启动链路。
- 看板改动用 InAppBrowser 的 `evaluate` 做 DOM 级断言（截图常因面板不可见失败）。
- 改桥/看板后实测三态：键盘可用、手柄缺失时 auto 落键盘、手柄插入自动回切（无手柄环境看日志 `input mode:` 行即可）。
