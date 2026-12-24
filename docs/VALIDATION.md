# 抽取基线验证记录

日期：2026-12-24。环境：Windows、Python 3.12.4、Node.js 24.19.0、pnpm 11.22.0。

| 检查 | 结果 |
|---|---|
| `python tools/test_offline.py --tb=short` | 439 passed，1 条第三方弃用警告，71.04 秒 |
| 测试网络隔离 | 外部网络允许连接数 0，外部连接尝试 0 |
| 测试实例隔离 | 配置及运行文件检查保持不变，没有在项目根生成 instance |
| `pnpm --dir frontend build` | TypeScript 检查及 Vite 生产构建通过 |
| Compose 基础配置检查 | 通过；仅配置解析，没有启动容器 |
| Compose 前后端分离覆盖配置检查 | 通过；仅配置解析，没有启动容器 |
| 待提交文件检查 | 未发现运行数据库、真实房源联系人、原服务器地址、现有 Git 凭据或依赖产物 |
| 原项目源码摘要核对 | 抽取清单中原文件摘要全部保持不变 |

配置检查命令如下，使用当前进程中的临时占位密码，仅跳过服务 env_file 读取，没有生成实际部署凭据：

```powershell
$env:POSTGRES_PASSWORD='local-config-check-only'
docker compose --env-file .env.example config --no-env-resolution --quiet
docker compose --env-file .env.example -f compose.yaml -f compose.separated.yaml config --no-env-resolution --quiet
```

首轮功能测试已通过 439 项，但隔离自检发现一次非测试运行时初始化在项目目录生成会话密钥。现已修复离线工具中显式 instance_path=None 的处理、清除该次生成文件，并以上表记录的完整回归重新验证通过。

真实模型准确率、真实邮件投递、飞书群事件、PostgreSQL 实库及租赁成交尚未验收。当前记录证明抽取后的代码和离线运行基础可用。

## 租赁条件确认与人工申请

2026-12-24 在独立基线上新增当前租赁需求：默认 application 流程、逐项事实及原话、费用范围和计费方式、含 5,000 美元月租、租期不限、两种租赁方案、人工申请队列与负责人。

- 完整离线回归：**478 passed**，1 条第三方弃用警告，71.67 秒；外部连接数为 0，运行配置与实例文件保持不变。
- 其中新流程 39 项测试，覆盖规则、错误/含糊证据、报价周期和币种、两种租赁形式、费用合并、幂等、普通回复和案件队列的真实调用路径、SMTP 失败/未知结果、未发送草稿不能解释 Yes、人工接手与 CSRF。
- 前端 TypeScript 与 Vite 生产构建通过。
- 本地实际 HTTP 验证：登录、静态资源、四个案件状态、联系人详情及两条人工申请队列记录通过；服务在 127.0.0.1:8010 运行隔离演示。
- 未连接真实模型或邮箱；演示条件与回复均明确为虚构数据，不代表模型准确率或真实租房成功。
