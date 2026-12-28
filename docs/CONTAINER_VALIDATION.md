# 本地Linux容器与申请格式扩展

2026-12-28。当前以本机隔离容器验证替代此前“Docker未运行/镜像构建失败”的阻塞记录，不代表已部署目标生产服务器。

## 验证环境

- 使用 `Dockerfile.p2-local` 构建完整应用镜像；Vue先在宿主机构建，再复制至隔离构建目录。未声称默认多阶段Dockerfile已单独通过。
- Python 3.12、PostgreSQL 16、Redis 7、Celery prefork并发2，以及独立Beat调度器。
- 项目名固定 `rentflow-p2-container`，只使用专属测试卷与合成数据；不挂载真实instance，不带业务.env、模型密钥和真实邮箱。
- local_review模式、自动收发关闭、应用/Worker网络隔离。旧待发测试任务始终保留未发送，真实租成数0。

## 已验证11项

1. 应用就绪检查。
2. 合成数据库样本及隔离标记。
3. Linux prefork，实际2个Worker子进程。
4. Redis/Celery跨进程任务实际执行。
5. Worker停止时任务积压，启动后恢复且标记只保存一次。
6. Redis停止后就绪检查503。
7. Redis恢复后就绪200、再次完成队列任务。
8. PostgreSQL停止后就绪503。
9. PostgreSQL恢复后就绪200、再次完成队列任务。
10. 实际PostgreSQL导出到全新数据库，附件原字节、凭据解密、恢复任务隔离通过；源待发任务保持不变。
11. Beat心跳存在，未发送业务邮件、未产生真实成交。

修复了原容器样本工具沿用旧人工审核演练的问题；部署样本现在只验证基础设施，不通过人工或模拟成交伪造全自动租赁结果。

## 复现

先构建前端，执行 `python tools/prepare_p2_local.py`，按 `compose.p2-local.yaml` 启动该专属项目。然后运行：

```powershell
python tools/run_p2_container_acceptance.py
```

脚本会短暂停止专属测试项目的Worker、Redis和PostgreSQL；不停止其他项目，不删除数据卷。私有结果：`artifacts/p2-testing/container-acceptance.json`；原始命令日志：`container-command-private.json`。不要上传含业务数据的运行文件。

## 申请表新增范围

Word只处理能明确识别为租赁申请、且含已知字段占位符或内容控件标签的文件。按B承租/A担保填入授权信息；未知字段、复杂域、锁定/选择控件不猜填。签名和同意字段保持未签署，普通账单不改写。未知必填项会继续自动索取补充或可处理格式。

当前仍不支持任意网页自动提交、任意扫描申请表填写、所有Word/PDF格式或实际电子签署。真实公司资料仍待提供。

最新真实模型9个检查单元3通过、6因临时连接/协议异常失败，四轮协商组通过。该结果不是一次请求成功率，不能据此批准全自动真实上线。

## 本轮验证结果

- 完整离线回归779项通过，169.97秒，原配置及实例指纹未变，真实外部连接0。完整报告保留在 `artifacts/tests/full-word-release/`。
- 最后增加的复杂Word控件保护单独5项通过；包括未知必填项、签名保留、普通账单不改写、活动内容拒绝和实际附件入库路径。
- 前端类型检查及Vite构建通过；最终镜像再次构建和启动通过，Linux容器内Word填写及新队列任务实测通过。
- 11项容器结果在 `artifacts/p2-testing/container-acceptance.json`；公司数据均为合成，真实发信0。
