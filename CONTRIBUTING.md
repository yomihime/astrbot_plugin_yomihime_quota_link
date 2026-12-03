# 开发指南

## 环境

建议使用 Python 3.12 或更高版本，并在 AstrBot 的运行环境中调试插件。

README 记录实际验证过的宿主、系统、安装方式和测试范围。只有能指出缺失的接口或复现具体故障时，才在安装声明中排除受影响的版本，并在 `tests/test_dependencies.py` 记录依据。其他环境按用户反馈补充回归。前端构建锁文件、测试夹具和工具版本继续按可复现构建需求维护。

```bash
git clone https://github.com/yomihime/astrbot_plugin_yomihime_quota_link
cd astrbot_plugin_yomihime_quota_link
```

## 代码约定

- 插件入口固定为 `main.py`。
- 插件元数据维护在 `metadata.yaml`。
- 持久化数据写入 AstrBot `data` 目录，不写入源码目录。
- 网络请求使用异步库，不使用阻塞式 `requests`。
- 平台适配器应隔离失败状态，不让单个平台故障影响其他平台。
- 不在仓库中提交 API Key、Cookie、访问令牌或本地配置。

## 检查

```bash
ruff check .
ruff format --check .
python -m pytest -q
cd pages/frontend
npm ci
npm run typecheck
npm test
npm run build
```

卡片回归需要完整的固定 Noto 字体：将 `QUOTA_TEST_FONT` 指向已通过大小与 SHA256 校验的 `NotoSansCJKsc-Regular.otf`，设置 `QUOTA_REQUIRE_TEST_FONT=1` 后运行测试。字体常量见 `quota_link/presentation/font.py`。依赖矩阵覆盖 Pillow 10.0.0、12.3.0 和 13.0.0。Pillow 10 的回归组合使用 httpx 0.28.0 和 cryptography 44.0.3；`tests/fixtures/host-pillow13.txt` 模拟宿主保护三个已安装版本。Windows 作业使用 Python 3.12.12 执行原生存储和迁移测试。

完整回归还需将 `QUOTA_TEST_ASTRBOT_SOURCE` 指向独立的 AstrBot 4.29.1 源码夹具，固定提交为 `dffe922773725e9c178392c423676ad65044748c`；依赖与准备步骤见 [兼容性工作流](.github/workflows/dependency-compatibility.yml)。夹具须保留上游 LF 字节，打包链测试会校验 SDK 原始文件 SHA256；Windows 自动转换为 CRLF 会导致校验失败。新建夹具 checkout 时可使用命令级 `core.autocrlf=false`，不改全局 Git 配置或测试哈希。

Windows 离线测试建议设置 `PYTHONUTF8=1`。安全存储测试会检查临时目录及其祖先的原生所有者与可写权限；默认 Temp 或项目路径不符合安全条件时，用 pytest `--basetemp` 指定受信任祖先下一个尚不存在的专用合成测试目录。记录原路径的拒绝证据及新路径的检查结果，保留测试断言和现有 ACL。

新增平台适配器或监控逻辑时，请同时补充对应的测试和 README 文档。

安全存储与管理页的移植来源、宿主契约和验证限制见 `docs/SECURITY.md`。只用合成凭据测试；禁止用测试脚本迁移真实实例。原生 Windows I/O 与真实宿主部署需要分别验证，不可由 Linux 单测替代。

## 真实宿主预警回归

修复预警配置、命令或消息路径时，使用 [`scripts/real_host_regression`](scripts/real_host_regression/README.md) 将最终候选 ZIP 安装到独立官方 AstrBot 中复验。可选择 4.26.8、4.28.0、4.29.1 或 4.30.0 的固定提交。脚本覆盖真实网页 API、事件总线、定时任务、模型与人格路由及 OneBot 组件转换；外部供应商、模型响应和 QQ 网络发送采用合成替身。候选到期使用真实时间等待，运行目录必须全新。这个可选集成步骤与默认离线单测分开，须记录实际运行结果。
