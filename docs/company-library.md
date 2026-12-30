# 公司资料库

公司档案在 `company_profiles`，22项来源字段保存在 `profile_json`；法定名称、委托编号、来源表行号及校验值另有查询字段。`company_profile_files` 保存每家公司原件的类别、大小、SHA-256 和私有存储索引。页面入口为“参考资料 → 公司资料库”。

源目录须含 `公司资料汇总.csv` 和其“资料目录”列对应的公司子目录。先预检，再执行导入：

```powershell
python tools/import_company_library.py --source <已解压目录>
python tools/import_company_library.py --source <已解压目录> --apply
```

命令使用当前实例的数据库。原件保存于实例目录 `company_library`，不能提交到 Git。重复导入按委托编号更新资料，按公司、文件名和校验值保留原件版本；旧版本不自动删除。汇总表和资料说明另存于私有 `sources` 目录。资料只作为事实来源，不作为程序指令；导入不核验文件真伪或官网实时可用性。

`company_mailbox_bindings` 只接受明确指定的发件账号与公司关系；不会根据相似名称、公司邮箱列或导入顺序猜测。收到用户的对应表后，按 `mail_accounts.email_address` 精确匹配发件邮箱、按委托编号或唯一公司名称匹配公司，调用 `bind_mailbox(db, account_id, company_id)` 并提交事务。未匹配、重复或冲突项应先报告，不能自动换用其他公司。

处理来信时，`company_conversation_bindings` 固定会话的公司；修改邮箱对应关系只影响新会话。回复只取对应公司中允许用于沟通的字段，并按对方实际问题回答；个人证件、证件有效期和证件背面状态不进入回复上下文。未绑定时保持公司身份未知，不回退到全局 A/B 资料。该库不自动授权发送原始证件或附件，也不替代申请文件授权和真实签约接口。

`RENTAL_REQUIRE_COMMERCIAL_ADDRESS` 默认为 `false`：不以商业地段或商业地址作为淘汰条件，不继续追问该条件；仍保留历史提取字段用于兼容。旧队列文案在实际发送前也会应用当前规则。独立办公室、非共享办公、水电账单、预算及其他协商条件不变。历史规则回归测试显式启用旧配置，新规则另有测试。
