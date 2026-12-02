# 运维、备份、迁移与回滚

以下以原生 root 管理、固定非 root `douyin-monitor` 账号运行举例：

```sh
export DPM_HOME=/opt/douyin-presence-monitor
export PATH="$DPM_HOME/bin:$PATH"
```

所有应用持久文件在该根目录下；配置、通知切换和数据库恢复材料在 config，SQLite、锁和初始化标记在 data，JSON 日志在 logs，备份在 backups，导出在 exports，版本在 releases，真实单元在 systemd。`/etc/systemd/system/douyin-presence-monitor.service` 仅是指向根内单元的注册链接。只有 OS 账号/组与服务注册在根外；系统依赖、journal 和 systemd 临时凭据不属于应用持久文件。

## 健康与日志

```sh
douyin-monitor status
douyin-monitor --json health
douyin-monitor doctor
systemctl status douyin-presence-monitor.service --no-pager
journalctl -u douyin-presence-monitor.service -n 100 --no-pager
douyin-monitor logs --stream error --limit 100
```

分别看进程心跳、采集健康、目标活动估计和 outbox。心跳新鲜不代表采集推进、上游或 Telegram 正常。`health` 和容器探针 `python -m douyin_monitor.health` 检查进程心跳与采集进度，并计入登录失败或限流后的退避时间。日志轮转/清理由应用执行，不依赖外部 `/var/log` 文件。

容器探针仅读取运行元数据。`douyin-monitor health` 另读各目标的最后状态，两种入口都跳过观测和 outbox 历史统计。`logs --follow --limit N` 先显示最近 N 条匹配记录，再按文件位置继续读取新记录，并跟踪保留期内的轮转文件。自定义日志目录须专用且权限为 `0700`。采集运行期间，即使所有目标暂停，空闲维护也会按保留期清理活动日志及归档。

### 采集进度与有效状态

- 采集线程在身份检查、目标请求、落库、等待和停止阶段写入 `runtime.collector`。独立心跳只续进程心跳，不会续采集期限；两者更新元数据采用写事务锁，防止覆盖彼此字段。
- 当前工作阶段健康预算为 `max(90, request_timeout * 4)` 秒，等待阶段从真正计划的下一次尝试时间计算，包含账号与目标的退避。它是卡顿诊断预算，不是抖音心跳/离线阈值，也不是对网络调用的强制总时限。
- 缺少新版本采集元数据时显示不可用，不退回“仅心跳即健康”。所有目标暂停时允许调度空闲；暂停或已删除历史不被当成当前采集任务。重启后旧成功样本不是本次进程已验证的状态。
- 新响应需通过 `max(90, poll_seconds * 3)` 秒新鲜度检查；陈旧或不合理未来的服务器时间转为未知，不触发离线。服务器正时差允许至多60秒；这是时钟容差，不是额外活跃宽限。新鲜响应中的旧活跃时间仍可正常判断疑似离线。
- 相邻样本的连续性预算为 `max(90, 3 * poll_seconds, 3 * 启用目标数 * 1秒)`，其中 1 秒是目标请求之间的最小间隔。例如启用 100 个目标、轮询 30 秒时，连续性预算为 300 秒，响应新鲜窗口为 90 秒。本次进程最后确认的样本在采集时有效、距采样已超过 90 秒但仍在 300 秒内时，健康的采集器会将该目标显示为 `effective_mode=unknown`、`response_freshness=stale`、`reason=awaiting_scheduled_sample`。下一条新鲜样本仍可与上次有效样本比较。
- `health` JSON 分开给出 `process`、`collector`、`targets`。顶层 `healthy`/退出码只衡量进程和采集调度，所以正常退避期间可以 `healthy=true` 而目标状态仍为未知。发送端/outbox仍须单独检查。
- `status`/普通 `doctor` 增加 `health`；目标 `mode` 为有效视图，`recorded_mode` 保留最后落库分类，停止/卡采集/响应陈旧时有效视图降为未知。只读视图不会改业务状态、写样本或补发通知。
- 外部监控可定期调用 `health`，结合服务管理器或 Compose 的运行状态，检测采集卡顿与进程停止。

### 短暂中断后的分类变化

按默认配置，前两次连续超时只记入采样。恢复有效采样时，比较保留的最后有效服务器/活跃时间所对应分类：若与当前分类不同，发一条 `recovered` 通知，说明当前分类及中断前后分类不同，不创建虚假的 `online`/`offline` 事件。相同分类且此前未告警仍静默；此前已告警则沿用恢复提醒，分类变化不额外多发一条。

比较采用当前配置阈值；初次基线或没有旧有效观测时不猜变化。普通重启仍重建基线，即使首轮超时、尚未成功又重启也不跨过基线边界；真正从已有未知中断恢复时才保留分类比较资格。基线失效保护与State在同一事务中保存在meta，并绑定当时的最后成功时间；成功采样后清除。新增分类信息位于恢复事件payload，不改变State序列化字段或schema 2，旧程序仍可读取数据；不重写历史事件或已入队通知。第三次超时后的正常恢复提醒不受基线保护抑制。

## 只读历史诊断

```sh
douyin-monitor diagnostics
douyin-monitor --json diagnostics
douyin-monitor diagnostics --target <已配置的sec_uid或完整主页URL> --limit 10000
```

命令读取一次一致的 SQLite 只读快照，可在采集服务运行、实例锁被持有时执行。不联网、不读取 Cookie/Bot Token、不修改数据库业务记录、不写应用日志、不发送通知，不改查询频率、600 秒活跃阈值或超时策略。仅支持 schema 2；数据库尚未初始化时显示无样本。

“只读”指使用 SQLite `mode=ro` 与 `query_only`，不是文件系统绝对零写入：WAL 数据库的读取仍可能创建/使用 `-wal`、`-shm` 协调文件。原生安装建议以数据库所属服务账号执行，避免 root 在停服时创建归属错误的辅助文件：`sudo -u douyin-monitor "$DPM_HOME/bin/douyin-monitor" diagnostics`。不使用 `immutable=1` 忽略在线 WAL；停服后若曾用 root 管理，启动前按本页权限规则检查辅助文件归属。不要为诊断删除在线 WAL/SHM 或放宽凭据权限。

显示内容：

- **活跃时间推进**按插入顺序比较相邻有效采样。诊断按当前启用目标数和轮询设置计算 `comparison_gap_limit_seconds`。首次样本建立基线，失败、未知或间隔过大后的首个有效样本重新建立基线。活跃时间倒退显示为 `regressed`，响应顺序倒退显示为 `out_of_order`。
- **距上次观测推进**：从上次确认增加的采样记录时间算起，不从目标的 `last_active_time` 算起。它是采集器记录时间，不是目标操作时间；不同历史版本可能在请求前或完成后记录。中间出现异常、中断或当前数据过期会明确提示，不能把这个时长解释成连续离线/持续未更新。
- **响应新鲜度**使用 `freshness_limit_seconds = max(90, poll_seconds * 3)` 秒。最后一条有效样本的记录时间和服务器时间都须落在这个窗口内，目标数只影响样本间的连续性预算。最新样本失败时显示不可用，同时单独显示最近有效响应的年龄。服务器与采样时间相差超过 300 秒，或任一时间晚于诊断时刻，显示时间异常。每条历史响应也按其采样时刻检查是否已经陈旧。新鲜响应可以携带很久以前的活跃时间。

默认每个目标最多读取最新 10000 条记录（`--limit` 范围 1–10000），输出 `history_truncated` 标明是否还有更早记录。若窗口内没有找到可确认的推进，时长为未知，不把窗口长度、首次样本时间或当前状态当成上次推进。暂停目标会标明已暂停，但仍可查看其已有历史。此命令是展示，不作为自动重启或告警健康门；返回 0 只表示诊断读取成功。

JSON 包括 `progress`、三态 `advanced_since_previous`（true/false/null）、`last_advance_observed_at`、`seconds_since_last_advance`、`continuous_since_last_advance`、`response_freshness`、`response_age_seconds`、`last_valid_response_age_seconds` 及窗口元数据。未知数值使用 null。默认中文展示不打印 sec_uid；JSON 为便于多目标关联会包含已配置目标标识与标签，仍属于私人运维数据，不公开上传。

## 启用 Telegram 私聊菜单

将通知接收方配置为使用者与机器人的私聊。一个机器人只能由一个实例接收更新。如果已有 webhook 或另一个程序正在长轮询这个机器人，先确定由哪个程序处理会话。通知发送可以独立运行。

原生部署执行 `sudo systemctl edit douyin-presence-monitor.service`，加入以下内容并保存。

```ini
[Service]
Environment=DPM_TELEGRAM_MENU=1
```

执行 `sudo systemctl restart douyin-presence-monitor.service`。Compose 部署在项目的 `.env` 中设置 `DPM_TELEGRAM_MENU=1` 后执行 `docker compose up -d`。前台运行可直接使用 `douyin-monitor run --telegram-menu`。使用 `--once` 或 `--no-notify` 时菜单监听关闭。

在配置好的私聊里发 `/menu` 查看首页，也可以用 `/status`、`/events`、`/settings` 直达各页。只有该私聊的接收人能操作。服务只需通过现有 Telegram 网络配置出站访问 Bot API，无需域名、固定公网 IP 或端口转发。

首页的「今日时间轴」显示北京时间零点到当前的记录。「往日时间轴」按目标列出仍有采样的日期，点日期可翻看当天记录。相邻且分类一致的采样合并展示，单次采样显示为时点。分类沿用采样时的判断，修改今天的阈值不会重算往日记录。历史可见范围由数据库中实际保留的采样决定。

设置确认后保存在实例数据库中，重启后继续生效。采集器在下次调度时应用，已发出的请求可能先完成。修改疑似离线阈值或恢复目标后，下一次成功采样重新建立判断基线。`config show` 与 `targets list` 显示实际设置。停机使用本地命令编辑配置时会将当前菜单设置一并写回配置文件。增加或移除目标、修改通知接收方和更新凭据仍通过本地管理命令操作。

`douyin-monitor --json status` 的 `runtime.menu_worker` 显示菜单监听状态。`running` 表示已成功轮询，`webhook_active` 表示已配置 webhook，`poll_conflict` 表示轮询遇到冲突。解决轮询冲突后重启服务即可恢复菜单。服务重启后请从当前菜单重新选择要修改的设置。

## 修改、秘密与权限

```sh
systemctl stop douyin-presence-monitor.service
douyin-monitor config set poll_seconds 60
douyin-monitor config validate
# 核对下述权限，再启动
systemctl start douyin-presence-monitor.service
```

目标使用 `targets add|pause|resume|remove`（参数见 --help）；移除配置保留历史，不自动发现好友。抖音凭据用 `credentials update` 在可信 TTY 隐藏输入并验证同一观察账号。不同观察账号须新建独立实例，不改 observer_uid 绕过数据库绑定。

Telegram 用 `notify setup`：新机器人先 `/start`，普通私聊不要旧话题；pending/blocked 未解决前拒绝切换。`outbox retry ID` 只重试原目的地，`outbox discard ID --reason TEXT` 是明确放弃并保留审计，不能为了通过检查自动清空。

原生权限契约：

| 路径 | 所有者 | 权限 |
|---|---|---|
| 根、bin、releases、current、systemd、docs | root:root | 目录/启动器 0755，普通代码/文档 0644；服务不可写 |
| config/ | root:douyin-monitor | 0750 |
| config/config.json | root:douyin-monitor | 0640；普通配置非秘密 |
| config/douyin_session、telegram_token | root:root | 0600，绝不能授予服务组读取 |
| data/、logs/、backups/、exports/ | douyin-monitor:douyin-monitor | 0700，运行数据文件 0600 |

单元只对两个秘密使用 LoadCredential，配置使用真实源路径，取得实例锁后重新读取。不要新增 `LoadCredential=config.json`，否则 pause/remove 与启动可能使用不同配置快照。不要用 DynamicUser、StateDirectory、LogsDirectory 把数据重新分散到 `/var`。

服务停止后，按 README 核对运行目录和具名运行文件的所有权。原生部署的普通配置由 root 与服务组持有，权限 0640。秘密文件及含旧令牌的恢复副本仅管理员可读。旧版 data 中遗留的私密材料也须保留原所有者。

## 备份与恢复

```sh
douyin-monitor backup
```

默认 `$DPM_HOME/backups/` 每次创建独立私有目录，含 config.json、monitor.sqlite3、manifest.json；SQLite backup API 提供在线一致性快照，不直接复制运行中的 SQLite/WAL/SHM。普通备份**不含秘密**；需要另在可信密码管理器或受控 root-only 备份保存凭据。备份含私人目标、目的地和历史，不能公开上传。

恢复前核验摘要、quick_check、支持的版本/账号绑定，并在隔离目录真正恢复、核对计数与队列：

```sh
systemctl stop douyin-presence-monitor.service
douyin-monitor restore "$DPM_HOME/backups/<backup-directory>"
douyin-monitor config validate
# 检查恢复后凭据仍匹配账号/机器人；修复运行目录所有权
systemctl start douyin-presence-monitor.service
douyin-monitor status
```

restore 拒绝运行中的实例，验证后保留替换前安全快照。配置与 SQLite 的普通文件替换不是跨资源原子事务。若 config 下有通知或数据库恢复标记，或 data 中有初始化及旧版恢复标记，先查看对应操作记录，**不要删除标记或修改绑定强行启动**。通知切换中断用停止状态的 `notify recover`；restore 中断依本版本恢复协议重试同一已核验备份，不混用不相关快照。初始化中断须人工确认其部分文件再重新 init。修复后检查配置、数据库、凭据和目录权限完整一致。

通知切换产生的 `notification-recovery-*` 是 0700 的私密目录，其中有旧令牌。成功后保留至本次切换验收完成；确认服务使用新凭据、撤销停用的旧令牌并确认没有待恢复标记后，由管理员清理该次副本。恢复命令会识别同一管理账号控制目录中的旧标记。原生部署若有遗留在服务账号可写目录中的旧标记，管理员应停机保全现场，依据独立受信备份核实材料和目标路径，再在受控环境中恢复。对于同一普通管理账号拥有的旧目录，可直接以该账号运行原来的恢复命令。若来源无法独立确认，在受控的新实例目录使用已核验的配置、数据库和匹配凭据重新恢复；保留旧现场以便核查。

普通目标数据库文件被截断或损坏时，restore 会保存可读取的原始字节。若仍有 SQLite 活跃连接或无法安全处置的 WAL/SHM/回滚日志，停止服务和所有数据库使用者，确认原实例锁已经释放，完整保全旧 data、配置及全部 SQLite 辅助文件。在由管理员控制的独立恢复根目录下准备新的私有 data、config 目录，用明确的 `--state-dir` 和 `--config` 从可信备份恢复至新目录。验收账号绑定、行数、未决通知和权限后再按停服迁移流程切换实例。原现场及其 WAL、SHM 和 journal 保持成套保存，避免删除或拼接辅助文件。

## 原生安装器的边界

`packaging/native/install.py` 是离线、首次安装工具，需要同版本源码发行包和 wheel。默认 `--no-systemd`；只有显式 `--systemd` 才创建系统账号、执行 systemctl link/daemon-reload。它不 init、不 enable、不 start。

- 新根目录必须不存在，父目录已存在且受信任；禁止软链接祖先与路径穿越。
- 已有根目录、已有系统单元一律拒绝，包含空目录、半成品、运行实例和同版本 release。没有覆盖/强制选项。
- 安装失败保留现场，不自动删除用户文件或回滚 OS 账号。管理员核查后可只移除本次新建的半成品再重试。
- `--dry-run` 无写入/子进程；它显示请求的系统注册计划，不代表目标机器的实际账号/服务冲突已通过真实安装检查。
- 真实 `--systemd` 根只允许在 `/opt/` 或 `/srv/` 下，祖先必须 root 所有、不可由其他用户写入且可穿越；ProtectHome=yes 下不能在 /root 或 /home 运行。
- `--no-systemd` 允许普通用户在私有目录验证；目录由当前用户持有，不自动将其提升成生产服务。
- 不把已建 venv 随意移动到另一根：pip 控制台脚本有绝对 shebang。搬迁需在最终路径重新建 venv，并重新生成单元路径。

## 同一根内升级

v0.1.0 与 v0.2.0 都使用配置和数据库 schema 2。v0.2.0 首次运行时会为既有采样创建时间轴索引，可以直接查看保留期内的历史记录。回滚时使用与旧版本匹配的配置和备份。保留历史备份标签以便追溯，不改写已有备份的版本或数据。

首次安装器不会覆盖旧根。升级由管理员显式操作，发布方需先完成测试。保持稳定 bin 启动器和现有 config/data/logs/backups；不要在原 venv 中 pip upgrade。

1. 在根内 `releases/<新版本>/` 创建全新目录（`mkdir` 而不是忽略已存在的 `mkdir -p`）；拒绝已有版本、任何软链接或异常所有者。
2. 放入核验过的可信 wheel，在**最终路径**创建 venv；例如 `python3 -m venv "$DPM_HOME/releases/<新版本>/venv"`，随后用该 venv Python 执行 `-m pip --isolated install --no-index --no-deps --no-cache-dir <wheel绝对路径>`。先 `--version`、`--help`，不启动第二个实例。
3. 若运行代码无需变动配置，可以在旧服务继续运行时完成该离线 staging；**切换前必须停止服务**并检查没有其他实例持有 data/monitor.lock。保留完整一致性备份、旧 current 目标、旧单元和凭据。
4. 检查新版本数据库/配置兼容性，在隔离副本验证迁移；不以真实目标作离线测试，不自动增删目标。
5. 在根内建立临时相对链接指向 `releases/<新版本>`，确认旧 current 也是根内链接，然后原子替换 current。不要用未校验的任意路径覆盖 current；不要在运行中切换。
6. 如果新版本改变服务沙箱或启动器，先备份旧文件到根内 backups，再按发布模板更新根内单元（替换 `@DPM_HOME@` 为真实根）和 bin。用 `systemd-analyze verify "$DPM_HOME/systemd/douyin-presence-monitor.service"` 检查，再 daemon-reload；注册链接仍指根内同一单元。
7. 修复权限后启动。核验实际 Python/版本、有效 systemd 路径、身份门禁、真实采样、outbox 与独立日志。明确通知测试必须核对准确 chat/thread/text 回执，不能只看 HTTP 200。

## 从旧分散式布局迁移

旧原型可能用 `/etc/douyin-presence-monitor` 存配置、`/var/lib/douyin-presence-monitor` 存数据、`/var/log/douyin-presence-monitor` 存日志，或在旧 `/opt/douyin-presence-monitor` 根内混放程序。上述仅是**旧来源**，不是新默认路径。

1. 在独立测试目录中完成离线 wheel、Docker、v1→v2 数据副本迁移验证，旧服务继续工作。不要让安装器对现有根强制覆盖。
2. 记录旧有效单元、版本、current/程序路径、账号 UID/GID、真实数据库和配置来源。DynamicUser 的 `/var/lib`/`/var/log` 可能是 systemd 私有目录别名，必须找到真实来源，不盲目跟随任意链接。
3. 经明确维护窗口授权后停止旧服务，确认锁与进程退出；制作一致性数据库/配置/秘密备份，保留旧程序和单元。核对样本数、事件 ID、未知计数、发送状态、旧 chat/thread/bot 绑定。
4. 为首次安装腾出**不存在的最终根**：如旧程序已占用默认根，先将它完整保留在受控临时回滚位置，不能直接删除。备份旧系统单元并移除其旧注册（包括旧 enable 链接），daemon-reload；不要影响其他服务。
5. 对最终根执行新安装器 `--systemd`（不启动），随后把旧来源的匹配配置/秘密放入 config、SQLite 放入 data、保留日志放入 logs；在根内 backups 保存完整旧程序/配置/秘密/单元回滚快照（秘密副本 root-only）。**已有配置不运行 init**；旧 v1 配置由 CLI 校验规范化，数据库迁移先用隔离副本验证。
6. 按权限表修复所有者，config validate、离线 doctor；授权启动后核验绑定、采样、旧队列和准确测试回执。不得伪造丢失时间段事件或默默丢弃队列。
7. 仅在验收和回滚保留期满足后清理旧 `/etc`、`/var` 来源与临时回滚位置，避免留下第二套明文秘密。最终应用负载/数据只保留在新根；注册链接与专用 OS 账号除外。

## 回滚

- 先停止当前服务、保存失败现场。程序回滚必须匹配配置/数据库版本；v2 数据库不能直接交给 v1 程序。
- 对兼容数据库的同根升级，可以将 current 原子换回旧根内 release，并恢复匹配单元/启动器。对模式迁移，恢复同一时间点的旧程序、配置、凭据、数据库与单元。
- 检查私有目录、锁、WAL/SHM 与日志所有者；daemon-reload、再启动，核验身份、采样和通知绑定。
- 恢复旧数据会丢失备份之后的记录，已发到 Telegram 的消息不能撤销；不宣称跨平台无损事务回滚。

## Docker 维护、升级与回滚

Compose 的 `DPM_INSTANCE_ROOT` 必须始终指向同一个绝对宿主目录；其 config/data/logs/backups/exports 对应容器 `/app` 子目录。镜像另由 Docker 管理，不属于宿主 instance。

```sh
# 在 packaging/docker，先设置 DPM_INSTANCE_ROOT
docker compose stop monitor
docker compose -f compose.yaml -f compose.setup.yaml run --rm -it monitor config validate
docker compose -f compose.yaml -f compose.setup.yaml run --rm -it monitor restore /app/backups/<backup-directory>
# 核验后，用不含 setup override 的配置启动
docker compose up -d
```

日常只读命令无需 override；init/config/targets/credentials/notify setup/restore 等写配置命令需 override。根文件系统仍只读、同样非 root。新镜像先用唯一测试标签在隔离实例离线验证，再停止旧容器、备份、切换镜像。回滚保留旧镜像 ID/摘要与匹配数据快照，不能只换 tag 而忽略模式版本。Docker 不需要宿主专用系统账号；挂载所有者是 UID/GID 10001，秘密 0600。不要把宿主原生 root-only 秘密改成组可读来凑容器权限。

## 卸载与网络诊断

停止并禁用服务后，仅移除本程序注册链接；根目录及专用账号默认保留供恢复。彻底删除根目录/账号须另行确认，先检查账号没有其他用途。不删除共享 Python、Docker、代理服务。Compose 使用 down 时不顺带删除实例数据。

抖音直连、Telegram 用显式配置代理，不继承 shell HTTP_PROXY；分别诊断。非 JSON、零时间、字段缺失、429、超时都不等于目标离线，不关闭 TLS 校验或绕过身份绑定。

## 验收边界

部署验证必须区分：离线单元测试、wheel/sdist 安装、模板/Compose 语法、真实非 root 沙箱、升级恢复演练、最终获授权账号的实际采样和精确通知回执。前几项成功不能替代最后的部署验收。
