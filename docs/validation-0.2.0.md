# v0.2.0 验证与复现

v0.2.0 支持 Linux 和 Python 3.11 及以上版本，配置与 SQLite 数据库均使用 schema 2。

## 从发行源码复现

在 v0.2.0 源码根目录执行以下命令。测试使用临时目录、合成账号和本地 HTTP 服务。指定刚构建的 wheel 会同时运行原生离线安装测试。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install build
.venv/bin/python -m pip install -e .
.venv/bin/python -m build
DPM_TEST_WHEEL="$PWD/dist/douyin_presence_monitor-0.2.0-py3-none-any.whl" \
  PYTHONPATH=src .venv/bin/python -W error::ResourceWarning \
  -m unittest discover -s tests -p 'test_*.py' -v
.venv/bin/douyin-monitor --version
```

## 功能与权限覆盖

- 菜单测试使用合成 Telegram 更新，检查私聊身份、设置确认、过期按钮和重启后的重复投递。采集测试检查生效后的配置与调度。
- 时间轴测试使用真实 SQLite 文件，覆盖北京时间跨午夜、不同目标、缺少采样、旧库、日期和记录翻页。
- 健康与通知测试覆盖响应过期、未知状态恢复、退避和队列中原始通知目的地。备份与恢复测试检查校验、故障回滚及配置文件权限。
- 安装测试核对 wheel 元数据、CLI 和 Docker 版本，实际在临时目录安装并执行命令。需要切换系统用户的权限测试在普通用户环境中显示为跳过。

## 容器入口与配置

```sh
docker compose -f packaging/docker/compose.yaml config --quiet
docker compose -f packaging/docker/compose.yaml -f packaging/docker/compose.setup.yaml config --quiet
docker build -f packaging/docker/Dockerfile -t douyin-presence-monitor:0.2.0 .
docker run --rm --network none --read-only --cap-drop ALL \
  --security-opt no-new-privileges:true douyin-presence-monitor:0.2.0 --version
```

GitHub Actions 对 main 分支推送和拉取请求运行 Python 3.11、3.12、3.13 测试以及 Docker 构建。每次运行的结果和跳过项可按提交查看。[GitHub Actions](https://github.com/xxvcc/douyin-presence-monitor/actions/workflows/ci.yml)
