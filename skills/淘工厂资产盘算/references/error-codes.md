# 失败摘要 error_code 对照

退出码 2 时，最终 `summary.error_code` 给出固定枚举的停止原因。代码不含路径、公司名、订单号或异常原文；`summary.reason` 仍是原有的笼统取值，仅为兼容旧调用方保留。所有情形都保留现场，不删锁或状态，不绕过校验。

## 续跑输入与批次绑定

| error_code | 含义 | 处理方向 |
|---|---|---|
| `journal_exists_resume_required` | 该公司已有运行记录但未带 `--resume` | 本轮中断恢复加 `--resume`；新一轮换新批次 |
| `resume_journal_missing` | 续跑路径找不到公司运行记录 | 核对原批次路径，找回原运行记录 |
| `export_state_without_company_journal` | 缺公司记录但已有导出工作目录或凭证 | 核实原批次状态与待恢复任务 |
| `resume_identity_mismatch` | 续跑的公司/日期/模式/输出位置与原记录不同 | 改回原参数 |
| `folder_has_files_without_journal` | 公司目录已有账单但无运行记录 | 使用新批次，不采用旧目录 |
| `legacy_in_folder_state` | 公司目录内有旧版运行状态 | 核实旧任务后迁移，或用新批次 |
| `serial_resume_inputs_mismatch` | 多公司续跑的公司顺序或输入变了 | 恢复原公司顺序与参数 |
| `serial_binding_missing` | 带 `--resume` 但该批次没有输入绑定 | 核对批次目录；不采用旧批次 |
| `serial_batch_not_empty` / `serial_company_journal_exists` | 新一轮指向了非空批次或已有公司记录 | 换新的空批次目录 |
| `serial_source_ref_missing` | `--source-message-ref` 缺少消息编号 | 提供真实消息编号，或省略该参数 |
| `serial_source_ref_invalid` | `--source-message-ref` 编号格式无效 | 使用小写 `m` 加 5 至 12 位数字格式的真实编号，或省略该参数 |
| `serial_source_ref_conflict` | 消息句柄与批次记录不一致 | 沿用批次已记录的句柄 |
| `serial_companies_invalid` / `serial_company_folder_collision` | 公司为空、重复或目录名冲突 | 修正公司列表 |
| `serial_option_value_missing` / `serial_option_unsupported` / `serial_option_duplicate` / `serial_batch_folder_required` | 多公司入口参数不合法（不接收凭据、fetch） | 修正命令行 |
| `serial_transport_unsupported` | 多公司使用了 `cookie` transport | 改用默认或 `playwright` |
| `record_logout_requires_resume` / `no_pending_company_switch` | `--record-logout` 用在了非换号场景 | 仅在 `planned_company_switch` 后与 `--resume` 同用 |

## 成果被改动或凭证不符

| error_code | 含义 | 处理方向 |
|---|---|---|
| `export_receipt_identity_mismatch` | 发布凭证与本次公司/目录/日期不符 | 核实是否混入其他运行 |
| `source_folder_file_set_mismatch` | 公司目录的账单文件集合与本次发布不一致 | 移走多出的文件或找回缺失文件 |
| `source_file_modified` | 已完成阶段的账单被外部修改 | 恢复原文件后续跑 |
| `journal_unsafe_filename` | 运行记录含不安全文件名 | 记录损坏，人工核实 |
| `fine_workbook_not_unique` | 本次处罚表不是唯一一份 | 核实处罚分片 |
| `fine_modified_without_lookup_proof` / `fine_modified_without_erp_proof` | 处罚表已变化但没有对应回填凭证 | 用内部备份恢复原处罚表后续跑 |
| `erp_receipt_mismatch` / `erp_output_modified` | ERP 结果凭证不符或已交付分片被改 | 核实 ERP 导出，不进入合并 |
| `main_workbook_exists_before_merge` | 合并前目标主表已存在且无摘要 | 可能是合并中断，核实后处理 |
| `merged_workbook_modified` / `main_workbook_modified` / `main_workbook_modified_before_publish` / `main_workbook_modified_during_publish` / `main_workbook_modified_after_recalc` | 主表在对应阶段被外部修改 | 不自动覆盖，核实后恢复 |
| `recalc_candidate_modified` | 重算候选文件发布前变化 | 拒绝发布，保留现场核实 |
| `key_amount_validation_failed` | 关键金额缓存或来源无法核验，或合计差额超过半分 | 查看 `key_amounts.mismatches` 和工作簿明细，处理后原批次续跑 |
| `validation_template_not_unique` | 无法唯一定位校验模板 | 检查合并 skill 的模板资源 |

## Hosting 与 ERP 恢复参数

| error_code | 含义 |
|---|---|
| `hosting_recovery_requires_resume` / `hosting_legacy_mtime_requires_task_id` | 恢复参数组合不完整 |
| `hosting_recovery_wrong_stage` / `hosting_recovery_already_published` | 当前阶段不适用 Hosting 恢复 |
| `hosting_recovery_state_not_unique` / `hosting_recovery_not_uncertain` / `hosting_recovery_identity_mismatch` | 导出状态不唯一、不是不确定创建，或公司/日期不符 |
| `erp_scope_approval_requires_resume` | ERP 范围授权未与 `--resume` 同用 |

## 启动预检与其他

| error_code | 含义 |
|---|---|
| `preflight_recalc_engine_missing` | 找不到 LibreOffice Kit 或 Node；设置 `TGC_RECALC_NODE` / `TGC_RECALC_CLI` |
| `preflight_recalc_helper_missing` / `preflight_dependency_missing` | 依赖 skill 的脚本或模板缺失 |
| `preflight_template_invalid` | 盘算模板结构无效 |
| `preflight_destination_invalid` | 输出位置的上级不是目录 |
| `fine_product_lookup_failed` | 淘工厂订单/商品接口响应无法识别或查询失败；账单已保留，可原批次续跑 |
| `dependency_import_failed` | Python 依赖导入失败（openpyxl、lxml 等） |
| `filesystem_or_network_error` | 文件系统或网络层错误 |
| `unexpected_runtime_error` | 未预期的运行时异常，需看代码排查 |
| `heartbeat_interval_invalid` / `progress_stage_unknown` | 进度参数或内部阶段名无效 |
| `unclassified` | 尚未归类的校验停止（结构验收、重算、对账等子模块），按阶段进度定位 |

回填阶段的会话失效不属于失败：它返回退出码 3 与 `awaiting_agent`，见主 SKILL.md §5。
