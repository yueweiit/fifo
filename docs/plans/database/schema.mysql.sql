-- 轻量进销存 V1 · 空库评审草案 · MySQL 8.0.46 / InnoDB
-- 仅供隔离空库建模。调用方选择目标库。无业务数据、凭证、删表、关约束或迁移脚本。
SET NAMES utf8mb4;

-- 1. 主体、权限与审计
CREATE TABLE `app_user` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `login_name` VARCHAR(96) NOT NULL COMMENT '登录标识，写入前统一规范化',
  `display_name` VARCHAR(128) NOT NULL COMMENT '显示名称',
  `status` VARCHAR(24) NOT NULL COMMENT '启用或停用状态码',
  `locale` VARCHAR(32) NOT NULL COMMENT '界面语言及地区代码',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`login_name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='系统用户';

-- 1. 主体、权限与审计
CREATE TABLE `business_settings` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `business_start_at` DATETIME(6) NOT NULL COMMENT '业务启用时点，入账后锁定',
  `business_timezone` VARCHAR(64) NOT NULL COMMENT '核算时区标识',
  `activated_by` BIGINT UNSIGNED NOT NULL COMMENT '启用人',
  `activated_at` DATETIME(6) NOT NULL COMMENT '实际启用时间',
  PRIMARY KEY (`id`),
  KEY `ix_1` (`activated_by`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='新账启用设置';

-- 1. 主体、权限与审计
CREATE TABLE `store` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `entity_id` BIGINT UNSIGNED NOT NULL COMMENT '所属核算主体',
  `platform` VARCHAR(32) NOT NULL COMMENT '平台编码',
  `external_store_id` VARCHAR(128) NOT NULL COMMENT '外部店铺稳定标识',
  `name` VARCHAR(192) NOT NULL COMMENT '店铺名称',
  `active` TINYINT NOT NULL DEFAULT 1 COMMENT '是否启用',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`entity_id`, `platform`, `external_store_id`),
  CONSTRAINT `ck_store_1` CHECK (active IN (0,1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='店铺';

-- 1. 主体、权限与审计
CREATE TABLE `store_currency_revision` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '店铺资料中的交易币种版本',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '所属店铺',
  `revision` INT NOT NULL COMMENT '同店递增的配置修订号',
  `currency` CHAR(3) NOT NULL COMMENT '交易币种大写三字母代码',
  `effective_from` DATE NOT NULL COMMENT '按核算时区生效的首日',
  `recorded_by` BIGINT UNSIGNED NOT NULL COMMENT '配置人',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '配置记录时间',
  `request_key` VARCHAR(96) NOT NULL COMMENT '同店保存请求幂等键',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`store_id`, `revision`),
  UNIQUE KEY `uk_2` (`store_id`, `request_key`),
  UNIQUE KEY `uk_3` (`id`, `store_id`, `currency`),
  KEY `ix_1` (`store_id`, `effective_from`, `revision`),
  KEY `ix_2` (`recorded_by`),
  CONSTRAINT `ck_store_currency_revision_1` CHECK (revision>0 AND CHAR_LENGTH(TRIM(request_key))>0),
  CONSTRAINT `ck_store_currency_revision_2` CHECK (REGEXP_LIKE(currency,'^[A-Z]{3}$','c'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='店铺交易币种版本';

-- 1. 主体、权限与审计
CREATE TABLE `auth_identity` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `user_id` BIGINT UNSIGNED NOT NULL COMMENT '用户',
  `provider` VARCHAR(48) NOT NULL COMMENT '身份提供方，local 表示本地',
  `subject_key` VARCHAR(192) NOT NULL COMMENT '提供方内部身份标识',
  `password_hash` VARCHAR(255) NULL COMMENT '本地口令散列，外部登录为空',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`provider`, `subject_key`),
  KEY `ix_2` (`user_id`),
  CONSTRAINT `ck_auth_identity_1` CHECK ((provider='local' AND password_hash IS NOT NULL AND CHAR_LENGTH(password_hash)>0) OR (provider<>'local' AND password_hash IS NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='登录身份';

-- 1. 主体、权限与审计
CREATE TABLE `auth_session` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `user_id` BIGINT UNSIGNED NOT NULL COMMENT '所属用户',
  `session_digest` CHAR(64) NOT NULL COMMENT '会话凭证摘要',
  `expires_at` DATETIME(6) NOT NULL COMMENT '到期时间',
  `revoked_at` DATETIME(6) NULL COMMENT '撤销时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`session_digest`),
  KEY `ix_2` (`user_id`, `revoked_at`, `expires_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='用户会话';

-- 1. 主体、权限与审计
CREATE TABLE `role` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `code` VARCHAR(64) NOT NULL COMMENT '角色编码',
  `name` VARCHAR(128) NOT NULL COMMENT '显示名称',
  `status` VARCHAR(24) NOT NULL COMMENT '角色状态',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='角色';

-- 1. 主体、权限与审计
CREATE TABLE `permission` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `code` VARCHAR(96) NOT NULL COMMENT '权限编码',
  `scope_type` VARCHAR(24) NOT NULL COMMENT '全局或店铺权限',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`code`),
  CONSTRAINT `ck_permission_1` CHECK (scope_type IN ('global','store'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='操作权限';

-- 1. 主体、权限与审计
CREATE TABLE `role_permission` (
  `role_id` BIGINT UNSIGNED NOT NULL COMMENT '授权角色',
  `permission_id` BIGINT UNSIGNED NOT NULL COMMENT '操作权限',
  PRIMARY KEY (`role_id`, `permission_id`),
  KEY `ix_1` (`permission_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='角色权限';

-- 1. 主体、权限与审计
CREATE TABLE `user_role` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `user_id` BIGINT UNSIGNED NOT NULL COMMENT '被授权用户',
  `role_id` BIGINT UNSIGNED NOT NULL COMMENT '获授角色',
  `store_scope` VARCHAR(16) NOT NULL COMMENT '全部或指定店铺',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`user_id`, `role_id`),
  KEY `ix_2` (`role_id`),
  CONSTRAINT `ck_user_role_1` CHECK (store_scope IN ('all','selected'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='用户授权';

-- 1. 主体、权限与审计
CREATE TABLE `user_role_store` (
  `user_role_id` BIGINT UNSIGNED NOT NULL COMMENT '所属用户授权',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '允许访问的店铺',
  PRIMARY KEY (`user_role_id`, `store_id`),
  KEY `ix_1` (`store_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='授权店铺';

-- 1. 主体、权限与审计
CREATE TABLE `audit_log` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `request_id` VARCHAR(96) NOT NULL COMMENT '关联请求或任务号',
  `actor_type` VARCHAR(32) NOT NULL COMMENT '用户或后台任务',
  `actor_id` VARCHAR(96) NOT NULL COMMENT '操作者或任务标识快照',
  `action` VARCHAR(96) NOT NULL COMMENT '动作编码',
  `entity_type` VARCHAR(64) NOT NULL COMMENT '对象类型',
  `entity_id` VARCHAR(160) NOT NULL COMMENT '对象标识或复合键',
  `reason` VARCHAR(500) NULL COMMENT '操作理由',
  `before_values` JSON NULL COMMENT '变更前脱敏摘要',
  `after_values` JSON NULL COMMENT '变更后脱敏摘要',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '记录时间',
  PRIMARY KEY (`id`),
  KEY `ix_1` (`request_id`),
  KEY `ix_2` (`entity_type`, `entity_id`, `recorded_at`),
  KEY `ix_3` (`actor_type`, `actor_id`, `recorded_at`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='操作审计';

-- 2. 同步与商品目录
CREATE TABLE `source_account` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `source_code` VARCHAR(32) NOT NULL COMMENT '来源系统编码',
  `account_key` VARCHAR(128) NOT NULL COMMENT '业务账号标识，不含凭据',
  `active` TINYINT NOT NULL DEFAULT 1 COMMENT '是否启用',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`source_code`, `account_key`),
  CONSTRAINT `ck_source_account_1` CHECK (active IN (0,1))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='来源账号';

-- 2. 同步与商品目录
CREATE TABLE `sync_checkpoint` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `source_account_id` BIGINT UNSIGNED NOT NULL COMMENT '来源账号',
  `stream` VARCHAR(48) NOT NULL COMMENT '同步任务类型',
  `completed_until` DATETIME(6) NULL COMMENT '已成功覆盖的窗口上界',
  `cursor_value` VARCHAR(768) NULL COMMENT '来源分页位置',
  `lease_until` DATETIME(6) NULL COMMENT '任务锁到期时间',
  `lease_version` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '抢占版本号',
  `next_run_at` DATETIME(6) NULL COMMENT '下次执行时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`source_account_id`, `stream`),
  KEY `ix_2` (`next_run_at`, `lease_until`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='同步游标';

-- 2. 同步与商品目录
CREATE TABLE `sync_run` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `checkpoint_id` BIGINT UNSIGNED NOT NULL COMMENT '同步任务',
  `window_start` DATETIME(6) NOT NULL COMMENT '查询窗口起点',
  `window_end` DATETIME(6) NOT NULL COMMENT '查询窗口终点',
  `run_mode` VARCHAR(24) NOT NULL COMMENT '常规或人工补拉',
  `request_key` VARCHAR(96) NOT NULL COMMENT '请求幂等键',
  `lease_version` BIGINT UNSIGNED NOT NULL COMMENT '领取时的锁版本',
  `started_at` DATETIME(6) NOT NULL COMMENT '开始时间',
  `ended_at` DATETIME(6) NULL COMMENT '结束时间',
  `status` VARCHAR(24) NOT NULL COMMENT '执行状态',
  `read_count` INT NOT NULL DEFAULT 0 COMMENT '读取对象数',
  `applied_count` INT NOT NULL DEFAULT 0 COMMENT '生效对象数',
  `error_code` VARCHAR(96) NULL COMMENT '失败原因码',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`checkpoint_id`, `request_key`),
  KEY `ix_2` (`checkpoint_id`, `started_at`),
  CONSTRAINT `ck_sync_run_1` CHECK (window_end>window_start AND (ended_at IS NULL OR ended_at>=started_at)),
  CONSTRAINT `ck_sync_run_2` CHECK (read_count>=0 AND applied_count>=0),
  CONSTRAINT `ck_sync_run_3` CHECK (run_mode IN ('scheduled','backfill'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='同步执行记录';

-- 2. 同步与商品目录
CREATE TABLE `sync_issue` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `run_id` BIGINT UNSIGNED NOT NULL COMMENT '首次发现异常的执行记录',
  `object_key` VARCHAR(192) NOT NULL COMMENT '来源对象标识',
  `source_version` VARCHAR(128) NOT NULL COMMENT '来源版本或内容摘要',
  `reason_code` VARCHAR(96) NOT NULL COMMENT '问题编码',
  `state` VARCHAR(24) NOT NULL COMMENT '重试或复核状态',
  `attempts` INT NOT NULL DEFAULT 0 COMMENT '重试次数',
  `next_retry_at` DATETIME(6) NULL COMMENT '下次重试时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`run_id`, `object_key`, `source_version`, `reason_code`),
  KEY `ix_2` (`state`, `next_retry_at`),
  CONSTRAINT `ck_sync_issue_1` CHECK (attempts>=0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='同步异常';

-- 2. 同步与商品目录
CREATE TABLE `catalog_item` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `source_account_id` BIGINT UNSIGNED NOT NULL COMMENT '来源账号',
  `source_key` VARCHAR(160) NOT NULL COMMENT '来源对象标识',
  `code` VARCHAR(128) NULL COMMENT '来源商品编码',
  `name` VARCHAR(255) NOT NULL COMMENT '商品名称',
  `specification` VARCHAR(255) NULL COMMENT '规格说明',
  `source_modified_at` DATETIME(6) NULL COMMENT '来源修改时间',
  `content_hash` CHAR(64) NOT NULL COMMENT '内容摘要',
  `status` VARCHAR(24) NOT NULL COMMENT '来源状态',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`source_account_id`, `source_key`),
  KEY `ix_2` (`source_account_id`, `code`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='精致目录条目';

-- 2. 同步与商品目录
CREATE TABLE `product` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `local_sku` VARCHAR(128) NULL COMMENT '本地商品编码，未维护时为空',
  `name` VARCHAR(255) NOT NULL COMMENT '本地显示名称',
  `status` VARCHAR(24) NOT NULL COMMENT '启用或停用状态',
  `input_version` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '库存事实修订号，用于并发重算校验',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`local_sku`),
  KEY `ix_2` (`status`, `name`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='本地实物商品';

-- 2. 同步与商品目录
CREATE TABLE `catalog_link` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `item_id` BIGINT UNSIGNED NOT NULL COMMENT '精致目录条目',
  `revision` INT NOT NULL COMMENT '条目内版本号',
  `product_id` BIGINT UNSIGNED NULL COMMENT '关联实物商品，解绑时为空',
  `action` VARCHAR(24) NOT NULL COMMENT '关联或解除关联',
  `operator_id` BIGINT UNSIGNED NULL COMMENT '操作人，系统动作另见审计',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '操作时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`item_id`, `revision`),
  KEY `ix_2` (`product_id`),
  KEY `ix_3` (`operator_id`),
  CONSTRAINT `ck_catalog_link_1` CHECK (revision>0),
  CONSTRAINT `ck_catalog_link_2` CHECK ((action='link' AND product_id IS NOT NULL) OR (action='unlink' AND product_id IS NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='目录关联版本';

-- 2. 同步与商品目录
CREATE TABLE `sku_rule` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '销售店铺',
  `sales_sku` VARCHAR(128) NOT NULL COMMENT '销售编码',
  `revision` INT NOT NULL COMMENT '同店同编码版本号',
  `effective_at` DATETIME(6) NOT NULL COMMENT '生效时点',
  `status` VARCHAR(24) NOT NULL COMMENT '版本状态',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`store_id`, `sales_sku`, `revision`),
  KEY `ix_2` (`store_id`, `sales_sku`, `effective_at`, `revision`),
  CONSTRAINT `ck_sku_rule_1` CHECK (revision>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='店铺销售编码版本';

-- 2. 同步与商品目录
CREATE TABLE `sku_component` (
  `rule_id` BIGINT UNSIGNED NOT NULL COMMENT '销售编码版本',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '实际出库商品',
  `component_role` VARCHAR(16) NOT NULL COMMENT '正价或赠品用途',
  `units_per_pack` INT NOT NULL COMMENT '每份对应实物件数',
  PRIMARY KEY (`rule_id`, `product_id`, `component_role`),
  KEY `ix_1` (`product_id`),
  CONSTRAINT `ck_sku_component_1` CHECK (component_role IN ('sale','gift') AND units_per_pack>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='销售组合明细';

-- 2. 同步与商品目录
CREATE TABLE `product_rule` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '实物商品',
  `effective_on` DATE NOT NULL COMMENT '生效业务日',
  `revision` INT NOT NULL COMMENT '同日版本号',
  `product_type` VARCHAR(24) NOT NULL COMMENT '稳健、新品或不跌价',
  `safe_qty` INT NOT NULL DEFAULT 0 COMMENT '共享安全库存件数',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '维护人',
  `reason` VARCHAR(500) NOT NULL COMMENT '变更依据',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '记录时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`product_id`, `effective_on`, `revision`),
  UNIQUE KEY `uk_2` (`id`, `product_id`),
  KEY `ix_3` (`operator_id`),
  CONSTRAINT `ck_product_rule_1` CHECK (revision>0 AND safe_qty>=0),
  CONSTRAINT `ck_product_rule_2` CHECK (product_type IN ('stable','new','exempt'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='商品核算规则版本';

-- 2. 同步与商品目录
CREATE TABLE `provision_policy` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `effective_on` DATE NOT NULL COMMENT '生效业务日',
  `revision` INT NOT NULL COMMENT '同日版本号',
  `stable_rate` DECIMAL(12,8) NOT NULL DEFAULT 0.01 COMMENT '稳健商品日比例',
  `new_rate` DECIMAL(12,8) NOT NULL DEFAULT 0.005 COMMENT '新品日比例',
  `cap_rate` DECIMAL(12,8) NOT NULL DEFAULT 0.90 COMMENT '单件累计上限比例',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '维护人',
  `reason` VARCHAR(500) NOT NULL COMMENT '参数调整原因',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '记录时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`effective_on`, `revision`),
  KEY `ix_2` (`operator_id`),
  CONSTRAINT `ck_provision_policy_1` CHECK (revision>0),
  CONSTRAINT `ck_provision_policy_2` CHECK (stable_rate BETWEEN 0 AND 1 AND new_rate BETWEEN 0 AND 1 AND cap_rate BETWEEN 0 AND 1)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='跌价参数版本';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_order` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `source_account_id` BIGINT UNSIGNED NOT NULL COMMENT '精致账号',
  `external_order_no` VARCHAR(160) NOT NULL COMMENT '精致订单标识',
  `order_scope` VARCHAR(24) NOT NULL COMMENT '正常销售或仅退款核对',
  `store_id` BIGINT UNSIGNED NULL COMMENT '销售店铺，未匹配时为空',
  `platform_order_no` VARCHAR(160) NULL COMMENT '平台订单号，供核查',
  `source_version` VARCHAR(128) NOT NULL COMMENT '最近接收的来源版本',
  `applied_revision_no` INT NULL COMMENT '生效财务版本号',
  `stock_revision_no` INT NULL COMMENT '实际扣库版本号',
  `paid_at` DATETIME(6) NULL COMMENT '生效付款时间',
  `refund_state` VARCHAR(32) NOT NULL COMMENT '精致退款状态，独立于财务确认',
  `refund_review_state` VARCHAR(24) NOT NULL DEFAULT 'none' COMMENT '退款核对进度 none、pending 或 confirmed',
  `stock_state` VARCHAR(32) NOT NULL COMMENT '库存处理状态',
  `reason_code` VARCHAR(96) NULL COMMENT '待处理原因',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`source_account_id`, `external_order_no`),
  KEY `ix_2` (`order_scope`, `stock_state`, `paid_at`, `id`),
  KEY `ix_3` (`store_id`, `paid_at`),
  KEY `ix_4` (`id`, `applied_revision_no`),
  KEY `ix_5` (`id`, `stock_revision_no`),
  KEY `ix_6` (`store_id`, `refund_review_state`, `id`),
  CONSTRAINT `ck_sales_order_4` CHECK (refund_review_state IN ('none','pending','confirmed')),
  CONSTRAINT `ck_sales_order_1` CHECK (order_scope IN ('sale','refund_reference')),
  CONSTRAINT `ck_sales_order_2` CHECK (order_scope<>'refund_reference' OR stock_revision_no IS NULL),
  CONSTRAINT `ck_sales_order_3` CHECK (stock_state<>'posted' OR (order_scope='sale' AND stock_revision_no IS NOT NULL AND paid_at IS NOT NULL AND store_id IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='销售订单';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_order_revision` (
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '销售订单',
  `revision_no` INT NOT NULL COMMENT '本地版本号',
  `source_version` VARCHAR(128) NOT NULL COMMENT '来源版本或指纹',
  `base_revision_no` INT NULL COMMENT '比对的本单前序版本',
  `content_hash` CHAR(64) NOT NULL COMMENT '标准化事实摘要',
  `store_id` BIGINT UNSIGNED NULL COMMENT '本版店铺',
  `paid_at` DATETIME(6) NULL COMMENT '本版精致付款时间',
  `refund_state` VARCHAR(32) NOT NULL COMMENT '本版退款状态',
  `fee_state` VARCHAR(32) NOT NULL COMMENT '交易费用完整性',
  `fulfillment_state` VARCHAR(32) NOT NULL COMMENT '发货核实状态',
  `evidence_ref` VARCHAR(160) NULL COMMENT '发货或变更依据索引',
  `observed_at` DATETIME(6) NOT NULL COMMENT '接收时点',
  `state` VARCHAR(24) NOT NULL COMMENT '本版核实状态',
  `reason_code` VARCHAR(96) NULL COMMENT '异常或复核原因',
  `source_order_amount` DECIMAL(20,6) NULL COMMENT '来源整单金额',
  `goods_amount` DECIMAL(20,6) NULL COMMENT '可分商品实收',
  `currency_revision_id` BIGINT UNSIGNED NULL COMMENT '按付款日匹配的原店铺币种版本',
  `currency` CHAR(3) NULL COMMENT '冻结的订单原币，退款沿用',
  `revenue_state` VARCHAR(32) NOT NULL COMMENT '收入分摊状态',
  `unallocated_revenue` DECIMAL(20,6) NULL COMMENT '已知待分收入',
  `time_change_mode` VARCHAR(24) NULL COMMENT '仅改付款时间时取 same_month 或 cross_month',
  `reviewed_by` BIGINT UNSIGNED NULL COMMENT '跨月更正确认或驳回的财务用户',
  `reviewed_at` DATETIME(6) NULL COMMENT '付款更正复核时间',
  PRIMARY KEY (`order_id`, `revision_no`),
  KEY `ix_1` (`order_id`, `source_version`, `content_hash`),
  KEY `ix_2` (`state`, `observed_at`),
  KEY `ix_3` (`store_id`),
  KEY `ix_4` (`order_id`, `base_revision_no`),
  KEY `ix_5` (`reviewed_by`),
  KEY `ix_6` (`currency_revision_id`, `store_id`, `currency`),
  UNIQUE KEY `uk_1` (`order_id`, `revision_no`, `currency`),
  CONSTRAINT `ck_sales_order_revision_6` CHECK ((currency IS NULL AND currency_revision_id IS NULL) OR (currency IS NOT NULL AND currency_revision_id IS NOT NULL AND store_id IS NOT NULL)),
  CONSTRAINT `ck_sales_order_revision_3` CHECK (time_change_mode IS NULL OR (time_change_mode IN ('same_month','cross_month') AND paid_at IS NOT NULL AND base_revision_no IS NOT NULL)),
  CONSTRAINT `ck_sales_order_revision_4` CHECK ((reviewed_by IS NULL AND reviewed_at IS NULL) OR (reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL)),
  CONSTRAINT `ck_sales_order_revision_5` CHECK (time_change_mode IS NULL OR time_change_mode<>'cross_month' OR (state IN ('pending_finance','superseded') OR (state IN ('approved','rejected') AND reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL))),
  CONSTRAINT `ck_sales_order_revision_1` CHECK (revision_no>0 AND (base_revision_no IS NULL OR base_revision_no<revision_no)),
  CONSTRAINT `ck_sales_order_revision_2` CHECK ((source_order_amount IS NULL AND goods_amount IS NULL AND unallocated_revenue IS NULL) OR currency IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='订单事实版本';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_order_line` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '所属订单',
  `revision_no` INT NOT NULL COMMENT '订单版本号',
  `source_line_key` VARCHAR(160) NOT NULL COMMENT '同一订单版内行标识',
  `sales_sku` VARCHAR(128) NULL COMMENT '精致销售编码',
  `packs` INT NULL COMMENT '来源份数，待核实时允许为空',
  `sku_rule_id` BIGINT UNSIGNED NULL COMMENT '采用的销售组合版本',
  `catalog_link_id` BIGINT UNSIGNED NULL COMMENT '采用的目录映射版本',
  `line_type` VARCHAR(24) NOT NULL COMMENT '实物、服务或待识别',
  `source_line_amount` DECIMAL(20,6) NULL COMMENT '行实收原值，缺失和零分开',
  `amount_state` VARCHAR(24) NOT NULL COMMENT '金额来源状态',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`order_id`, `revision_no`, `source_line_key`),
  UNIQUE KEY `uk_2` (`id`, `order_id`, `revision_no`),
  KEY `ix_3` (`order_id`, `revision_no`, `line_type`),
  KEY `ix_4` (`sku_rule_id`),
  KEY `ix_5` (`catalog_link_id`),
  CONSTRAINT `ck_sales_order_line_1` CHECK (packs IS NULL OR packs>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='订单行';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_component` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `line_id` BIGINT UNSIGNED NOT NULL COMMENT '来源订单行',
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '冗余订单键，用于阻止跨单分配',
  `revision_no` INT NOT NULL COMMENT '冗余订单版号，用于阻止跨版分配',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '实物商品',
  `component_role` VARCHAR(16) NOT NULL COMMENT '正价或赠品',
  `role_source` VARCHAR(32) NOT NULL COMMENT '用途依据类型',
  `role_evidence_ref` VARCHAR(160) NULL COMMENT '分类依据或复核凭证',
  `units_per_pack` INT NOT NULL COMMENT '每份实物件数',
  `units` INT NOT NULL COMMENT '实际出库件数',
  `revenue_basis_units` INT NOT NULL COMMENT '本次收入按件分配的基数，整单退款另按全部正价实物件数计算',
  `allocated_revenue` DECIMAL(20,6) NULL COMMENT '已分原币收入',
  `amount_source` VARCHAR(32) NOT NULL COMMENT '收入分配依据',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`line_id`, `product_id`, `component_role`),
  UNIQUE KEY `uk_2` (`id`, `order_id`, `revision_no`),
  UNIQUE KEY `uk_3` (`id`, `product_id`),
  UNIQUE KEY `uk_6` (`id`, `order_id`, `revision_no`, `component_role`),
  KEY `ix_4` (`product_id`),
  KEY `ix_5` (`line_id`, `order_id`, `revision_no`),
  CONSTRAINT `ck_sales_component_1` CHECK (units_per_pack>0 AND units>0),
  CONSTRAINT `ck_sales_component_2` CHECK ((component_role='sale' AND ((amount_source IN ('source_line','pending') AND revenue_basis_units=0) OR (amount_source IN ('line_units','remaining_units','order_units') AND revenue_basis_units=units))) OR (component_role='gift' AND amount_source='gift_excluded' AND revenue_basis_units=0 AND allocated_revenue IS NOT NULL AND allocated_revenue=0))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='实物拆分';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_fee` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '订单',
  `revision_no` INT NOT NULL COMMENT '订单版号',
  `fee_key` VARCHAR(128) NOT NULL COMMENT '费用行标识',
  `fee_type` VARCHAR(48) NOT NULL COMMENT '费用类别',
  `amount` DECIMAL(20,6) NULL COMMENT '来源金额',
  `currency` CHAR(3) NULL COMMENT '原币',
  `treatment` VARCHAR(16) NOT NULL COMMENT '已含、另扣或待核实',
  `occurred_at` DATETIME(6) NULL COMMENT '费用归属时点',
  `unallocated_amount` DECIMAL(20,6) NULL COMMENT '待归属商品金额',
  `reason_code` VARCHAR(96) NULL COMMENT '缺失或待核实原因',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`order_id`, `revision_no`, `fee_key`),
  UNIQUE KEY `uk_2` (`id`, `order_id`, `revision_no`),
  KEY `ix_3` (`treatment`, `occurred_at`),
  CONSTRAINT `ck_sales_fee_1` CHECK (treatment IN ('included','separate','unknown')),
  CONSTRAINT `ck_sales_fee_2` CHECK (amount IS NULL OR currency IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='精致交易费用';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_fee_allocation` (
  `fee_id` BIGINT UNSIGNED NOT NULL COMMENT '交易费用',
  `component_id` BIGINT UNSIGNED NOT NULL COMMENT '拆分商品',
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '共同订单',
  `revision_no` INT NOT NULL COMMENT '共同订单版号',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '已归属原币金额',
  `basis` VARCHAR(64) NOT NULL COMMENT '归属依据编码',
  PRIMARY KEY (`fee_id`, `component_id`),
  KEY `ix_1` (`fee_id`, `order_id`, `revision_no`),
  KEY `ix_2` (`component_id`, `order_id`, `revision_no`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='交易费用商品归属';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_refund` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '原订单',
  `source_refund_key` VARCHAR(160) NOT NULL COMMENT '系统为每笔财务确认的退款生成的稳定本地编号',
  `applied_revision_no` INT NULL COMMENT '生效退款版号',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`order_id`, `source_refund_key`),
  UNIQUE KEY `uk_2` (`id`, `order_id`),
  KEY `ix_3` (`id`, `applied_revision_no`),
  CONSTRAINT `ck_sales_refund_1` CHECK (CHAR_LENGTH(TRIM(source_refund_key))>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='退款流水';

-- 3. 订单、拆分与退款
CREATE TABLE `sales_refund_revision` (
  `refund_id` BIGINT UNSIGNED NOT NULL COMMENT '退款流水',
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '原订单',
  `revision_no` INT NOT NULL COMMENT '退款本地版本',
  `source_version` VARCHAR(128) NOT NULL COMMENT '核对所据的订单来源版本或指纹',
  `order_revision_no` INT NOT NULL COMMENT '确定原店铺和原币的订单版本，允许没有商品行',
  `refunded_on` DATE NOT NULL COMMENT '财务填写的实际退款日期，直接用于归月',
  `received_at` DATETIME(6) NOT NULL COMMENT '系统首次获知该笔退款的时间',
  `confirmed_by` BIGINT UNSIGNED NOT NULL COMMENT '确认退款金额及日期的财务用户',
  `confirmed_at` DATETIME(6) NOT NULL COMMENT '财务确认操作时间，不作退款归月依据',
  `request_key` VARCHAR(96) NOT NULL COMMENT '同一订单的财务确认请求幂等键',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '财务确认的原币退款额，按正数记录',
  `currency` CHAR(3) NOT NULL COMMENT '沿用原订单版本的币种',
  `allocation_basis` VARCHAR(32) NOT NULL COMMENT '分摊依据',
  `total_units` INT NULL COMMENT '分摊分母',
  `unallocated_amount` DECIMAL(20,6) NULL COMMENT '未分配的退款额',
  `state` VARCHAR(24) NOT NULL COMMENT '退款版本状态',
  `reason_code` VARCHAR(96) NULL COMMENT '未分配或待复核原因',
  PRIMARY KEY (`refund_id`, `revision_no`),
  UNIQUE KEY `uk_1` (`refund_id`, `revision_no`, `order_id`, `order_revision_no`),
  UNIQUE KEY `uk_2` (`order_id`, `request_key`),
  KEY `ix_2` (`refunded_on`, `state`),
  KEY `ix_3` (`refund_id`, `source_version`),
  KEY `ix_4` (`refund_id`, `order_id`),
  KEY `ix_5` (`order_id`, `order_revision_no`, `currency`),
  KEY `ix_6` (`confirmed_by`, `confirmed_at`),
  CONSTRAINT `ck_sales_refund_revision_1` CHECK (revision_no>0 AND (total_units IS NULL OR total_units>=0)),
  CONSTRAINT `ck_sales_refund_revision_2` CHECK (CHAR_LENGTH(TRIM(request_key))>0 AND state IN ('confirmed','superseded')),
  CONSTRAINT `ck_sales_refund_revision_3` CHECK (amount>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='退款事实版本';

-- 3. 订单、拆分与退款
CREATE TABLE `refund_allocation` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `refund_id` BIGINT UNSIGNED NOT NULL COMMENT '退款流水',
  `revision_no` INT NOT NULL COMMENT '退款版号',
  `order_id` BIGINT UNSIGNED NOT NULL COMMENT '原订单',
  `order_revision_no` INT NOT NULL COMMENT '已核实原单版号',
  `component_id` BIGINT UNSIGNED NOT NULL COMMENT '原单拆分商品',
  `component_role` VARCHAR(16) NOT NULL DEFAULT 'sale' COMMENT '固定为正价用途，复合外键排除赠品',
  `basis_units` INT NOT NULL COMMENT '本行参与分配件数',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '退款分配金额',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`refund_id`, `revision_no`, `component_id`),
  KEY `ix_2` (`refund_id`, `revision_no`, `order_id`, `order_revision_no`),
  KEY `ix_3` (`component_id`, `order_id`, `order_revision_no`, `component_role`),
  CONSTRAINT `ck_refund_allocation_1` CHECK (basis_units>0 AND component_role='sale'),
  CONSTRAINT `ck_refund_allocation_2` CHECK (amount>=0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='退款商品归属';

-- 4. 批次、费用与数量
CREATE TABLE `inventory_batch` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '共享实物商品',
  `batch_no` VARCHAR(64) NOT NULL COMMENT '唯一批号',
  `receipt_type` VARCHAR(24) NOT NULL COMMENT '采购、回库、盘盈或调增',
  `received_at` DATETIME(6) NOT NULL COMMENT '本次实际入库时间',
  `created_at` DATETIME(6) NOT NULL COMMENT '录入时间',
  `quantity` INT NOT NULL COMMENT '原入库件数',
  `remaining_qty` INT NOT NULL COMMENT '当前未出库件数',
  `purchase_price` DECIMAL(20,6) NULL COMMENT '原始采购单价，非采购可空',
  `shipping_cost` DECIMAL(20,6) NOT NULL DEFAULT 0 COMMENT '批次运费总额',
  `other_cost` DECIMAL(20,6) NOT NULL DEFAULT 0 COMMENT '批次其他费用总额',
  `unit_cost` DECIMAL(20,6) NOT NULL COMMENT '当前有效单位成本',
  `currency` CHAR(3) NOT NULL COMMENT '成本币种',
  `prior_stock_days` INT NOT NULL DEFAULT 0 COMMENT '入库前累计实际在库天数',
  `voided_at` DATETIME(6) NULL COMMENT '作废时点',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`batch_no`),
  UNIQUE KEY `uk_2` (`id`, `product_id`),
  KEY `ix_3` (`product_id`, `voided_at`, `received_at`, `id`),
  CONSTRAINT `ck_inventory_batch_1` CHECK (quantity>0 AND remaining_qty BETWEEN 0 AND quantity AND prior_stock_days>=0),
  CONSTRAINT `ck_inventory_batch_2` CHECK (receipt_type IN ('purchase','return','count_gain','adjustment_in')),
  CONSTRAINT `ck_inventory_batch_3` CHECK (unit_cost>=0 AND (purchase_price IS NULL OR purchase_price>=0)),
  CONSTRAINT `ck_inventory_batch_4` CHECK (receipt_type<>'purchase' OR purchase_price IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='入库批次';

-- 4. 批次、费用与数量
CREATE TABLE `stock_movement` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '共享实物商品',
  `qty_delta` BIGINT NOT NULL COMMENT '带方向的数量变化',
  `source_type` VARCHAR(32) NOT NULL COMMENT '来源单据类型',
  `source_line_id` BIGINT UNSIGNED NOT NULL COMMENT '来源明细主键，按来源类型核实',
  `action` VARCHAR(32) NOT NULL COMMENT '入库、销售扣减或调整等动作',
  `posting_key` VARCHAR(160) NOT NULL COMMENT '全局过账幂等键',
  `reverses_id` BIGINT UNSIGNED NULL COMMENT '被冲销的原流水',
  `effective_at` DATETIME(6) NOT NULL COMMENT '业务生效时间',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '记账时间',
  `actor_type` VARCHAR(24) NOT NULL COMMENT '操作者类别',
  `actor_id` VARCHAR(96) NOT NULL COMMENT '操作者或任务标识',
  `request_id` VARCHAR(96) NOT NULL COMMENT '请求追踪标识',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`posting_key`),
  UNIQUE KEY `uk_2` (`id`, `product_id`),
  KEY `ix_3` (`product_id`, `effective_at`, `id`),
  KEY `ix_4` (`source_type`, `source_line_id`, `action`),
  KEY `ix_5` (`reverses_id`, `product_id`),
  CONSTRAINT `ck_stock_movement_1` CHECK (qty_delta<>0),
  CONSTRAINT `ck_stock_movement_2` CHECK (CHAR_LENGTH(posting_key)>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='数量流水';

-- 4. 批次、费用与数量
CREATE TABLE `inbound_charge` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `source_type` VARCHAR(32) NOT NULL COMMENT '业务来源',
  `source_ref` VARCHAR(128) NOT NULL COMMENT '来源单号',
  `category` VARCHAR(32) NOT NULL COMMENT '运费或其他入库费用',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '整笔原币金额',
  `currency` CHAR(3) NOT NULL COMMENT '费用币种',
  `allocation_basis` VARCHAR(16) NOT NULL DEFAULT 'quantity' COMMENT '按数量、重量、体积或货值分摊',
  `document_date` DATE NOT NULL COMMENT '单据业务日',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '经办人',
  `request_key` VARCHAR(96) NOT NULL COMMENT '提交幂等键',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`request_key`),
  UNIQUE KEY `uk_2` (`source_type`, `category`, `source_ref`),
  KEY `ix_3` (`operator_id`),
  CONSTRAINT `ck_inbound_charge_1` CHECK (allocation_basis IN ('quantity','weight','volume','value')),
  CONSTRAINT `ck_inbound_charge_2` CHECK (category IN ('shipping','other'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='入库费用单';

-- 4. 批次、费用与数量
CREATE TABLE `inbound_charge_line` (
  `charge_id` BIGINT UNSIGNED NOT NULL COMMENT '费用单',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '参与批次',
  `receipt_qty` INT NOT NULL COMMENT '原入库数量快照',
  `basis_value` DECIMAL(24,8) NOT NULL COMMENT '分摊基数',
  `basis_unit` VARCHAR(24) NOT NULL COMMENT '计量单位',
  `allocated_amount` DECIMAL(20,6) NOT NULL COMMENT '批次获得的费用总额',
  PRIMARY KEY (`charge_id`, `batch_id`),
  KEY `ix_1` (`batch_id`),
  CONSTRAINT `ck_inbound_charge_line_1` CHECK (receipt_qty>0 AND basis_value>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='批次费用分摊';

-- 4. 批次、费用与数量
CREATE TABLE `cost_revision` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `category` VARCHAR(32) NOT NULL COMMENT '采购价、运费或其他费用',
  `charge_id` BIGINT UNSIGNED NULL COMMENT '相关费用单',
  `request_key` VARCHAR(96) NOT NULL COMMENT '调整幂等键',
  `reason` VARCHAR(500) NOT NULL COMMENT '调整依据',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '经办人',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '调整记录时间',
  `reverses_id` BIGINT UNSIGNED NULL COMMENT '被冲销的原调整单',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`request_key`),
  UNIQUE KEY `uk_2` (`reverses_id`),
  KEY `ix_3` (`charge_id`),
  KEY `ix_4` (`operator_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='成本调整单';

-- 4. 批次、费用与数量
CREATE TABLE `cost_revision_line` (
  `revision_id` BIGINT UNSIGNED NOT NULL COMMENT '成本调整单',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '受影响批次',
  `basis_qty` INT NOT NULL COMMENT '原始入库件数',
  `old_amount` DECIMAL(20,6) NOT NULL COMMENT '本项调整前总额',
  `new_amount` DECIMAL(20,6) NOT NULL COMMENT '本项调整后总额',
  `currency` CHAR(3) NOT NULL COMMENT '调整币种',
  PRIMARY KEY (`revision_id`, `batch_id`),
  KEY `ix_1` (`batch_id`),
  CONSTRAINT `ck_cost_revision_line_1` CHECK (basis_qty>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='批次成本修订';

-- 5. 分配、缺口与跌价
CREATE TABLE `fifo_revision` (
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '商品',
  `rev_no` BIGINT UNSIGNED NOT NULL COMMENT '商品内递增版本号',
  `source_key` VARCHAR(160) NOT NULL COMMENT '业务变更幂等标识',
  `from_at` DATETIME(6) NOT NULL COMMENT '最早重算时点',
  `input_version` BIGINT UNSIGNED NOT NULL COMMENT '开始计算时的输入版本',
  `state` VARCHAR(24) NOT NULL COMMENT '任务状态',
  `created_at` DATETIME(6) NOT NULL COMMENT '版本创建时间',
  PRIMARY KEY (`product_id`, `rev_no`),
  UNIQUE KEY `uk_1` (`product_id`, `source_key`),
  CONSTRAINT `ck_fifo_revision_1` CHECK (rev_no>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='商品分配核算版本';

-- 5. 分配、缺口与跌价
CREATE TABLE `stock_shortage` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `component_id` BIGINT UNSIGNED NOT NULL COMMENT '缺货拆分商品',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '商品',
  `valid_from_rev` BIGINT UNSIGNED NOT NULL COMMENT '生效起始版',
  `valid_to_rev` BIGINT UNSIGNED NULL COMMENT '失效版，不含',
  `initial_qty` INT NOT NULL COMMENT '最初缺口件数',
  `paid_at` DATETIME(6) NOT NULL COMMENT '订单付款时间',
  `created_at` DATETIME(6) NOT NULL COMMENT '记录时间',
  `estimate_batch_id` BIGINT UNSIGNED NULL COMMENT '历史暂估参考批次',
  `estimate_unit_cost` DECIMAL(20,6) NULL COMMENT '暂估单价',
  `estimate_currency` CHAR(3) NULL COMMENT '暂估币种',
  `estimate_source` VARCHAR(24) NOT NULL COMMENT '最近入库、手动或无依据',
  `estimated_at` DATETIME(6) NULL COMMENT '确立暂估的时间',
  `estimated_by` BIGINT UNSIGNED NULL COMMENT '手工暂估人',
  `estimate_reason` VARCHAR(500) NULL COMMENT '手工暂估依据',
  `revision` INT NOT NULL DEFAULT 1 COMMENT '暂估维护乐观锁',
  `active_component` BIGINT UNSIGNED GENERATED ALWAYS AS (CASE WHEN valid_to_rev IS NULL THEN component_id END) STORED COMMENT '仅当前有效缺口占用拆分商品唯一键',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`component_id`, `valid_from_rev`),
  UNIQUE KEY `uk_2` (`id`, `component_id`, `product_id`),
  KEY `ix_3` (`product_id`, `paid_at`, `id`),
  KEY `ix_4` (`product_id`, `valid_to_rev`, `valid_from_rev`),
  UNIQUE KEY `uk_5` (`active_component`),
  KEY `ix_6` (`estimated_by`),
  KEY `ix_7` (`component_id`, `product_id`),
  KEY `ix_8` (`product_id`, `valid_from_rev`),
  KEY `ix_9` (`estimate_batch_id`, `product_id`),
  CONSTRAINT `ck_stock_shortage_1` CHECK (initial_qty>0 AND revision>0 AND (valid_to_rev IS NULL OR valid_to_rev>valid_from_rev)),
  CONSTRAINT `ck_stock_shortage_2` CHECK ((estimate_source='unavailable' AND estimate_batch_id IS NULL AND estimate_unit_cost IS NULL AND estimate_currency IS NULL) OR (estimate_unit_cost IS NOT NULL AND estimate_unit_cost>=0 AND estimate_currency IS NOT NULL AND estimated_at IS NOT NULL AND ((estimate_source='last_receipt' AND estimate_batch_id IS NOT NULL) OR (estimate_source='manual' AND estimate_batch_id IS NULL AND estimated_by IS NOT NULL AND estimate_reason IS NOT NULL AND CHAR_LENGTH(TRIM(estimate_reason))>0))))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='销售缺口';

-- 5. 分配、缺口与跌价
CREATE TABLE `sale_cost_detail` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `component_id` BIGINT UNSIGNED NOT NULL COMMENT '销售拆分商品',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '共享商品',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '实际出库批次',
  `quantity` INT NOT NULL COMMENT '匹配件数',
  `unit_cost` DECIMAL(20,6) NOT NULL COMMENT '匹配时实际单位成本，币种同批次',
  `issued_at` DATETIME(6) NOT NULL COMMENT '原销售出库业务时点',
  `issue_seq` INT NOT NULL COMMENT '订单内同商品出库次序',
  `matched_at` DATETIME(6) NOT NULL COMMENT '匹配到批次的时间',
  `shortage_id` BIGINT UNSIGNED NULL COMMENT '后补成本对应的缺口',
  `posting_key` VARCHAR(160) NOT NULL COMMENT '核心过账标识',
  `valid_from_rev` BIGINT UNSIGNED NOT NULL COMMENT '起始版本',
  `valid_to_rev` BIGINT UNSIGNED NULL COMMENT '截止版本，不含',
  `cost_amount` DECIMAL(30,6) NOT NULL COMMENT '本次分配金额，包含批次尾差',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`posting_key`, `component_id`, `batch_id`, `valid_from_rev`),
  UNIQUE KEY `uk_2` (`id`, `component_id`, `product_id`, `batch_id`),
  KEY `ix_3` (`product_id`, `valid_to_rev`, `valid_from_rev`),
  KEY `ix_4` (`component_id`, `issue_seq`),
  KEY `ix_5` (`component_id`, `product_id`),
  KEY `ix_6` (`batch_id`, `product_id`),
  KEY `ix_7` (`shortage_id`, `component_id`, `product_id`),
  KEY `ix_8` (`product_id`, `valid_from_rev`),
  CONSTRAINT `ck_sale_cost_detail_1` CHECK (quantity>0 AND unit_cost>=0 AND issue_seq>0),
  CONSTRAINT `ck_sale_cost_detail_2` CHECK (valid_to_rev IS NULL OR valid_to_rev>valid_from_rev),
  CONSTRAINT `ck_sale_cost_detail_3` CHECK (cost_amount>=0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='实际出库成本';

-- 5. 分配、缺口与跌价
CREATE TABLE `batch_allocation` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '承担对象',
  `revision` INT NOT NULL COMMENT '批次内版本',
  `mode` VARCHAR(24) NOT NULL COMMENT '追溯入库或修改日生效',
  `effective_on` DATE NOT NULL COMMENT '生效日',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '实际修改时间',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '经办人',
  `reason` VARCHAR(500) NOT NULL COMMENT '变更原因',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`batch_id`, `revision`),
  UNIQUE KEY `uk_2` (`id`, `batch_id`),
  KEY `ix_3` (`batch_id`, `effective_on`, `revision`),
  KEY `ix_4` (`operator_id`),
  CONSTRAINT `ck_batch_allocation_1` CHECK (revision>0 AND mode IN ('from_arrival','from_change_date')),
  CONSTRAINT `ck_batch_allocation_2` CHECK (revision<>1 OR mode='from_arrival')
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='批次跌价归属版本';

-- 5. 分配、缺口与跌价
CREATE TABLE `batch_allocation_store` (
  `allocation_id` BIGINT UNSIGNED NOT NULL COMMENT '归属版本',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '承担店铺',
  PRIMARY KEY (`allocation_id`, `store_id`),
  KEY `ix_1` (`store_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='跌价承担店铺';

-- 5. 分配、缺口与跌价
CREATE TABLE `provision_movement` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '库存批次',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '关联商品',
  `business_date` DATE NOT NULL COMMENT '跌价业务日',
  `movement_type` VARCHAR(32) NOT NULL COMMENT '新增、转销、恢复或转移等类型',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '准备金变动额，增加为正，减少为负',
  `source_key` VARCHAR(160) NOT NULL COMMENT '来源事件标识',
  `calc_revision` BIGINT UNSIGNED NOT NULL COMMENT '核算起始版本',
  `valid_to_rev` BIGINT UNSIGNED NULL COMMENT '核算截止版本，不含',
  `policy_revision` BIGINT UNSIGNED NULL COMMENT '当日全局参数主键，凭证恢复历史准备时可空',
  `rule_revision` BIGINT UNSIGNED NULL COMMENT '当日商品规则主键，凭证恢复历史准备时可空',
  `cancel_source_id` BIGINT UNSIGNED NULL COMMENT '未发货取消的实物来源，纯缺口不得关联',
  `basis_date` DATE NULL COMMENT '待发补提对应的实际计提日，业务日为确认日',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`batch_id`, `business_date`, `movement_type`, `source_key`, `calc_revision`),
  UNIQUE KEY `uk_2` (`id`, `batch_id`),
  KEY `ix_3` (`business_date`, `movement_type`, `valid_to_rev`),
  KEY `ix_4` (`policy_revision`),
  KEY `ix_5` (`batch_id`, `product_id`),
  KEY `ix_6` (`rule_revision`, `product_id`),
  KEY `ix_7` (`product_id`, `calc_revision`),
  KEY `ix_8` (`product_id`, `valid_to_rev`),
  KEY `ix_9` (`cancel_source_id`, `batch_id`, `product_id`),
  UNIQUE KEY `uk_10` (`cancel_source_id`, `basis_date`, `calc_revision`),
  CONSTRAINT `ck_provision_movement_2` CHECK ((cancel_source_id IS NULL AND basis_date IS NULL AND movement_type<>'cancel_restore') OR (cancel_source_id IS NOT NULL AND ((movement_type='cancel_restore' AND basis_date IS NULL AND amount>=0) OR (movement_type='accrual' AND basis_date IS NOT NULL AND basis_date<=business_date AND amount>=0)))),
  CONSTRAINT `ck_provision_movement_1` CHECK (valid_to_rev IS NULL OR valid_to_rev>calc_revision),
  CONSTRAINT `ck_provision_movement_3` CHECK ((policy_revision IS NOT NULL AND rule_revision IS NOT NULL) OR (movement_type='return_restore' AND policy_revision IS NULL AND rule_revision IS NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='跌价流水';

-- 5. 分配、缺口与跌价
CREATE TABLE `provision_share` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `movement_id` BIGINT UNSIGNED NOT NULL COMMENT '跌价流水',
  `allocation_id` BIGINT UNSIGNED NOT NULL COMMENT '承担版本',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '所属批次',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '承担店铺',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '店铺分得的有符号金额',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`movement_id`, `allocation_id`, `store_id`),
  KEY `ix_2` (`store_id`, `movement_id`),
  KEY `ix_3` (`movement_id`, `batch_id`),
  KEY `ix_4` (`allocation_id`, `batch_id`),
  KEY `ix_5` (`allocation_id`, `store_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='跌价承担份额';

-- 5. 分配、缺口与跌价
CREATE TABLE `issue_part` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `cost_detail_id` BIGINT UNSIGNED NOT NULL COMMENT '出库成本明细',
  `component_id` BIGINT UNSIGNED NOT NULL COMMENT '原拆分商品',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '实物商品',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '原出库批次',
  `part_no` INT NOT NULL COMMENT '明细内分组号',
  `quantity` INT NOT NULL COMMENT '同库龄同跌价的件数',
  `prior_stock_days` INT NOT NULL COMMENT '出库时累计在库天数',
  `writeoff_amount` DECIMAL(20,6) NOT NULL COMMENT '本组已转销的跌价绝对额',
  `movement_id` BIGINT UNSIGNED NULL COMMENT '原转销流水',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`cost_detail_id`, `part_no`),
  UNIQUE KEY `uk_2` (`id`, `component_id`, `product_id`, `batch_id`),
  UNIQUE KEY `uk_3` (`id`, `product_id`),
  KEY `ix_4` (`cost_detail_id`, `component_id`, `product_id`, `batch_id`),
  KEY `ix_5` (`movement_id`, `batch_id`),
  CONSTRAINT `ck_issue_part_1` CHECK (quantity>0 AND part_no>0 AND prior_stock_days>=0 AND writeoff_amount>=0),
  CONSTRAINT `ck_issue_part_2` CHECK (writeoff_amount=0 OR movement_id IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='原出库分组';

-- 6. 盘点、取消与回库
CREATE TABLE `stock_count` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '盘点商品',
  `counted_at` DATETIME(6) NOT NULL COMMENT '实盘时间',
  `revision` INT NOT NULL COMMENT '盘点版本号',
  `actual_qty` BIGINT NOT NULL COMMENT '仓库录入的实际可售数量',
  `book_qty` BIGINT NOT NULL COMMENT '当时账面净结存，允许为负',
  `batch_remaining_qty` BIGINT NOT NULL COMMENT '当时可售批次余量',
  `unmatched_qty` BIGINT NOT NULL COMMENT '当时未补销售缺口',
  `basis_version` BIGINT UNSIGNED NOT NULL COMMENT '核实时依据的输入版本',
  `request_key` VARCHAR(96) NOT NULL COMMENT '提交幂等键',
  `actor_id` BIGINT UNSIGNED NOT NULL COMMENT '盘点人',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`request_key`),
  UNIQUE KEY `uk_2` (`product_id`, `counted_at`, `revision`),
  UNIQUE KEY `uk_3` (`id`, `product_id`),
  KEY `ix_4` (`actor_id`),
  CONSTRAINT `ck_stock_count_1` CHECK (revision>0 AND actual_qty>=0 AND batch_remaining_qty>=0 AND unmatched_qty>=0),
  CONSTRAINT `ck_stock_count_2` CHECK (book_qty=batch_remaining_qty-unmatched_qty)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='库存盘点';

-- 6. 盘点、取消与回库
CREATE TABLE `count_review` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `count_id` BIGINT UNSIGNED NOT NULL COMMENT '原盘点记录',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '原盘点商品',
  `component_id` BIGINT UNSIGNED NULL COMMENT '触发变更的销售拆分商品',
  `source_key` VARCHAR(160) NOT NULL COMMENT '触发变更唯一标识',
  `basis_version` BIGINT UNSIGNED NOT NULL COMMENT '重放输入版本',
  `replayed_batch_qty` BIGINT NULL COMMENT '重放至盘点前的批次余量',
  `replayed_unmatched_qty` BIGINT NULL COMMENT '重放后的销售缺口',
  `prior_delta` BIGINT NOT NULL COMMENT '已入账净差额',
  `target_delta` BIGINT NULL COMMENT '核实后应有差额',
  `correction_qty` BIGINT NULL COMMENT '本次调整件数',
  `state` VARCHAR(24) NOT NULL COMMENT '核对状态',
  `reason_code` VARCHAR(96) NOT NULL COMMENT '自动或人工判断依据编码',
  `reviewed_by` BIGINT UNSIGNED NULL COMMENT '人工复核人',
  `reviewed_at` DATETIME(6) NULL COMMENT '复核完成时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`count_id`, `source_key`),
  UNIQUE KEY `uk_2` (`id`, `product_id`),
  KEY `ix_3` (`state`, `count_id`),
  KEY `ix_4` (`reviewed_by`),
  KEY `ix_5` (`count_id`, `product_id`),
  KEY `ix_6` (`component_id`, `product_id`),
  CONSTRAINT `ck_count_review_1` CHECK ((replayed_batch_qty IS NULL OR replayed_batch_qty>=0) AND (replayed_unmatched_qty IS NULL OR replayed_unmatched_qty>=0)),
  CONSTRAINT `ck_count_review_2` CHECK ((target_delta IS NULL AND correction_qty IS NULL) OR (target_delta IS NOT NULL AND correction_qty IS NOT NULL AND correction_qty=target_delta-prior_delta))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='盘点差额核对';

-- 6. 盘点、取消与回库
CREATE TABLE `count_review_evidence` (
  `review_id` BIGINT UNSIGNED NOT NULL COMMENT '核对单',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '所属商品',
  `source_line_key` VARCHAR(160) NOT NULL COMMENT '来源明细标识',
  `source_version` VARCHAR(128) NOT NULL COMMENT '来源版本',
  `event_at` DATETIME(6) NOT NULL COMMENT '实际业务时点',
  `units` INT NOT NULL COMMENT '凭证关联件数',
  `batch_id` BIGINT UNSIGNED NULL COMMENT '可核实的批次',
  `evidence_type` VARCHAR(48) NOT NULL COMMENT '凭证类型',
  PRIMARY KEY (`review_id`, `source_line_key`, `source_version`),
  KEY `ix_1` (`review_id`, `product_id`),
  KEY `ix_2` (`batch_id`, `product_id`),
  CONSTRAINT `ck_count_review_evidence_1` CHECK (units>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='盘点核对证据';

-- 6. 盘点、取消与回库
CREATE TABLE `warehouse_policy` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `kind` VARCHAR(32) NOT NULL COMMENT '适用操作，库存调整须匹配同一类型',
  `revision` INT NOT NULL COMMENT '该操作的策略版本号',
  `approval_mode` VARCHAR(16) NOT NULL COMMENT '单人、双人或证据充分的系统盘点更正',
  `effective_at` DATETIME(6) NOT NULL COMMENT '生效时点',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '配置人',
  `reason` VARCHAR(500) NOT NULL COMMENT '调整审批模式的原因',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '记录时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`kind`, `revision`),
  UNIQUE KEY `uk_2` (`id`, `kind`, `approval_mode`),
  KEY `ix_3` (`kind`, `effective_at`, `revision`),
  KEY `ix_4` (`operator_id`),
  CONSTRAINT `ck_warehouse_policy_1` CHECK (revision>0 AND CHAR_LENGTH(TRIM(reason))>0),
  CONSTRAINT `ck_warehouse_policy_2` CHECK (approval_mode IN ('direct','dual') OR (approval_mode='automatic' AND kind='count_correction'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='仓库操作审批策略版本';

-- 6. 盘点、取消与回库
CREATE TABLE `inventory_adjustment` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '调整商品',
  `kind` VARCHAR(32) NOT NULL COMMENT '调整类型',
  `stock_count_id` BIGINT UNSIGNED NULL COMMENT '首次盘点调整的盘点记录',
  `review_id` BIGINT UNSIGNED NULL COMMENT '差额更正对应核对单',
  `original_adjustment_id` BIGINT UNSIGNED NULL COMMENT '更正或冲销的原单',
  `request_key` VARCHAR(96) NOT NULL COMMENT '请求幂等键',
  `source_action_key` VARCHAR(160) NULL COMMENT '业务凭证动作键，未发货取消必填',
  `confirmed_at` DATETIME(6) NULL COMMENT '仓库确认时间',
  `effective_at` DATETIME(6) NOT NULL COMMENT '业务生效时间',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '录入时间',
  `actor_id` BIGINT UNSIGNED NULL COMMENT '原制单用户，系统自动更正为空',
  `policy_id` BIGINT UNSIGNED NOT NULL COMMENT '提交时的审批策略版本',
  `approval_mode` VARCHAR(16) NOT NULL COMMENT '策略规定的审批模式',
  `confirmed_by` BIGINT UNSIGNED NULL COMMENT '实际确认人，待审或自动更正时为空',
  `reason` VARCHAR(500) NOT NULL COMMENT '调整原因',
  `cost_reference` VARCHAR(500) NULL COMMENT '无来源调增或盘盈的成本依据',
  `reversed_once` BIGINT UNSIGNED GENERATED ALWAYS AS (CASE WHEN kind='reversal' AND confirmed_at IS NOT NULL THEN original_adjustment_id END) STORED COMMENT '同一原单仅允许一次确认的整单冲销',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`request_key`),
  UNIQUE KEY `uk_2` (`source_action_key`),
  UNIQUE KEY `uk_3` (`stock_count_id`),
  UNIQUE KEY `uk_4` (`review_id`),
  UNIQUE KEY `uk_5` (`id`, `product_id`),
  KEY `ix_6` (`kind`, `confirmed_at`, `product_id`),
  UNIQUE KEY `uk_7` (`reversed_once`),
  KEY `ix_8` (`product_id`),
  KEY `ix_9` (`actor_id`),
  KEY `ix_10` (`stock_count_id`, `product_id`),
  KEY `ix_11` (`review_id`, `product_id`),
  KEY `ix_12` (`original_adjustment_id`, `product_id`),
  KEY `ix_13` (`policy_id`, `kind`, `approval_mode`),
  KEY `ix_14` (`confirmed_by`),
  KEY `ix_15` (`kind`, `effective_at`),
  CONSTRAINT `ck_inventory_adjustment_5` CHECK ((approval_mode='automatic' AND kind='count_correction' AND review_id IS NOT NULL AND actor_id IS NULL AND confirmed_by IS NULL) OR (approval_mode IN ('direct','dual') AND actor_id IS NOT NULL AND ((confirmed_at IS NULL AND confirmed_by IS NULL) OR (confirmed_at IS NOT NULL AND confirmed_by IS NOT NULL)))),
  CONSTRAINT `ck_inventory_adjustment_6` CHECK (approval_mode<>'dual' OR confirmed_by IS NULL OR (actor_id IS NOT NULL AND actor_id<>confirmed_by)),
  CONSTRAINT `ck_inventory_adjustment_1` CHECK (stock_count_id IS NULL OR review_id IS NULL),
  CONSTRAINT `ck_inventory_adjustment_2` CHECK (kind<>'unshipped_cancel' OR (source_action_key IS NOT NULL AND CHAR_LENGTH(TRIM(source_action_key))>0)),
  CONSTRAINT `ck_inventory_adjustment_3` CHECK (kind<>'reversal' OR original_adjustment_id IS NOT NULL),
  CONSTRAINT `ck_inventory_adjustment_4` CHECK (kind NOT IN ('untraced_gain','untraced_in') OR (cost_reference IS NOT NULL AND CHAR_LENGTH(TRIM(cost_reference))>0))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='库存调整单';

-- 6. 盘点、取消与回库
CREATE TABLE `inventory_adjustment_line` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `adjustment_id` BIGINT UNSIGNED NOT NULL COMMENT '调整单',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '调整商品',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '涉及的批次',
  `qty_delta` BIGINT NOT NULL COMMENT '批次变化件数',
  `unit_cost` DECIMAL(20,6) NOT NULL COMMENT '生效单位成本',
  `currency` CHAR(3) NOT NULL COMMENT '批次计价币种',
  `provision_delta` DECIMAL(20,6) NOT NULL COMMENT '跌价准备变化额',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`adjustment_id`, `batch_id`),
  UNIQUE KEY `uk_2` (`id`, `adjustment_id`, `product_id`, `batch_id`),
  UNIQUE KEY `uk_3` (`id`, `product_id`, `batch_id`),
  KEY `ix_4` (`adjustment_id`, `product_id`),
  KEY `ix_5` (`batch_id`, `product_id`),
  CONSTRAINT `ck_inventory_adjustment_line_1` CHECK (qty_delta<>0 AND unit_cost>=0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='调整批次明细';

-- 6. 盘点、取消与回库
CREATE TABLE `cancel_source` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `adjustment_id` BIGINT UNSIGNED NOT NULL COMMENT '仓库确认单',
  `component_id` BIGINT UNSIGNED NOT NULL COMMENT '原拆分商品',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '原实物商品',
  `shortage_id` BIGINT UNSIGNED NULL COMMENT '原缺口',
  `issue_part_id` BIGINT UNSIGNED NULL COMMENT '原实际出库分组',
  `batch_id` BIGINT UNSIGNED NULL COMMENT '恢复的原批次',
  `adjustment_line_id` BIGINT UNSIGNED NULL COMMENT '恢复原批次时的调整行',
  `quantity` INT NOT NULL COMMENT '本来源冲回件数',
  `cost_state` VARCHAR(16) NOT NULL COMMENT '实际、暂估或待核算',
  `cost_amount` DECIMAL(20,6) NULL COMMENT '冲回总成本',
  `currency` CHAR(3) NULL COMMENT '冲回币种',
  `evidence_ref` VARCHAR(128) NOT NULL COMMENT '取消凭证引用',
  `valid_from_rev` BIGINT UNSIGNED NOT NULL COMMENT '生效起始版本',
  `valid_to_rev` BIGINT UNSIGNED NULL COMMENT '失效版，不含',
  `unit_cost` DECIMAL(20,6) NULL COMMENT '对应的原单位成本',
  `cost_revision` BIGINT UNSIGNED NULL COMMENT '原计价依据版本号',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`adjustment_id`, `shortage_id`, `valid_from_rev`),
  UNIQUE KEY `uk_2` (`adjustment_id`, `issue_part_id`, `valid_from_rev`),
  UNIQUE KEY `uk_10` (`id`, `batch_id`, `product_id`),
  KEY `ix_3` (`adjustment_id`, `product_id`),
  KEY `ix_4` (`component_id`, `product_id`),
  KEY `ix_5` (`shortage_id`, `component_id`, `product_id`),
  KEY `ix_6` (`issue_part_id`, `component_id`, `product_id`, `batch_id`),
  KEY `ix_7` (`adjustment_line_id`, `adjustment_id`, `product_id`, `batch_id`),
  KEY `ix_8` (`product_id`, `valid_from_rev`),
  KEY `ix_9` (`product_id`, `valid_to_rev`),
  CONSTRAINT `ck_cancel_source_1` CHECK (quantity>0 AND (valid_to_rev IS NULL OR valid_to_rev>valid_from_rev)),
  CONSTRAINT `ck_cancel_source_2` CHECK ((shortage_id IS NOT NULL AND issue_part_id IS NULL AND batch_id IS NULL AND adjustment_line_id IS NULL) OR (shortage_id IS NULL AND issue_part_id IS NOT NULL AND batch_id IS NOT NULL AND adjustment_line_id IS NOT NULL)),
  CONSTRAINT `ck_cancel_source_3` CHECK ((cost_state='pending' AND cost_amount IS NULL AND unit_cost IS NULL AND currency IS NULL) OR (cost_state IN ('estimated','actual') AND cost_amount IS NOT NULL AND cost_amount>=0 AND unit_cost IS NOT NULL AND unit_cost>=0 AND currency IS NOT NULL AND cost_revision IS NOT NULL)),
  CONSTRAINT `ck_cancel_source_4` CHECK ((shortage_id IS NOT NULL AND cost_state IN ('estimated','pending')) OR (issue_part_id IS NOT NULL AND cost_state='actual'))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='未发货取消来源';

-- 6. 盘点、取消与回库
CREATE TABLE `return_source` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `adjustment_line_id` BIGINT UNSIGNED NOT NULL COMMENT '实物回库调整行',
  `product_id` BIGINT UNSIGNED NOT NULL COMMENT '回库商品',
  `batch_id` BIGINT UNSIGNED NOT NULL COMMENT '本次回库新批次',
  `issue_part_id` BIGINT UNSIGNED NULL COMMENT '原出库分组，手工补齐资料时可缺',
  `component_id` BIGINT UNSIGNED NULL COMMENT '可核实的原销售拆分行',
  `origin_batch_id` BIGINT UNSIGNED NULL COMMENT '已知的原批次，与本次回库批次分别记录',
  `manual_ref` VARCHAR(160) NULL COMMENT '人工退货凭证行和分组的稳定标识',
  `manual_note` VARCHAR(500) NULL COMMENT '原成本、历史天数和跌价的补录依据',
  `quantity` INT NOT NULL COMMENT '确认回库件数',
  `unit_cost` DECIMAL(20,6) NOT NULL COMMENT '原出库单位成本',
  `reversed_cost` DECIMAL(30,6) NULL COMMENT '回库月份冲回的成本，未核实原销售时留空',
  `restored_provision` DECIMAL(20,6) NOT NULL COMMENT '恢复的历史跌价金额',
  `currency` CHAR(3) NOT NULL COMMENT '原成本币种',
  `match_method` VARCHAR(32) NOT NULL COMMENT '仓库选定或确认推荐等方式',
  `preview_version` BIGINT UNSIGNED NOT NULL COMMENT '确认时预览依据版本',
  `cost_revision` BIGINT UNSIGNED NULL COMMENT '原成本依据版本号，人工补齐原资料时可空',
  `suggested_allocation_id` BIGINT UNSIGNED NULL COMMENT '回库当日原批次承担版本',
  `owner_choice` VARCHAR(32) NOT NULL COMMENT '沿用、重新选择或待分配',
  `restore_movement_id` BIGINT UNSIGNED NULL COMMENT '恢复跌价的流水',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`adjustment_line_id`, `issue_part_id`),
  KEY `ix_2` (`suggested_allocation_id`),
  KEY `ix_3` (`adjustment_line_id`, `product_id`, `batch_id`),
  KEY `ix_4` (`issue_part_id`, `product_id`),
  KEY `ix_5` (`restore_movement_id`, `batch_id`),
  UNIQUE KEY `uk_6` (`manual_ref`),
  KEY `ix_7` (`component_id`, `product_id`),
  KEY `ix_8` (`origin_batch_id`, `product_id`),
  CONSTRAINT `ck_return_source_3` CHECK ((match_method='manual_history' AND manual_ref IS NOT NULL AND CHAR_LENGTH(TRIM(manual_ref))>0 AND manual_note IS NOT NULL AND CHAR_LENGTH(TRIM(manual_note))>0) OR (match_method<>'manual_history' AND issue_part_id IS NOT NULL AND cost_revision IS NOT NULL AND reversed_cost IS NOT NULL AND manual_ref IS NULL AND manual_note IS NULL)),
  CONSTRAINT `ck_return_source_4` CHECK (reversed_cost IS NULL OR issue_part_id IS NOT NULL OR component_id IS NOT NULL),
  CONSTRAINT `ck_return_source_1` CHECK (quantity>0 AND unit_cost>=0 AND (reversed_cost IS NULL OR reversed_cost>=0) AND restored_provision>=0),
  CONSTRAINT `ck_return_source_2` CHECK (restored_provision=0 OR restore_movement_id IS NOT NULL)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='实物回库来源';

-- 6. 盘点、取消与回库
CREATE TABLE `return_provision_share` (
  `return_source_id` BIGINT UNSIGNED NOT NULL COMMENT '回库来源',
  `source_share_id` BIGINT UNSIGNED NOT NULL COMMENT '原销售转销份额',
  `restored_amount` DECIMAL(20,6) NOT NULL COMMENT '恢复的历史份额绝对值',
  PRIMARY KEY (`return_source_id`, `source_share_id`),
  KEY `ix_1` (`source_share_id`),
  CONSTRAINT `ck_return_provision_share_1` CHECK (restored_amount>=0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='回库历史跌价份额';

-- 7. 店铺费用与月报
CREATE TABLE `oa_expense_pull` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `corp_id` VARCHAR(128) NOT NULL COMMENT '组织业务标识',
  `expense_month` DATE NOT NULL COMMENT '费用月首日',
  `revision` INT NOT NULL COMMENT '取数版本',
  `payload_hash` CHAR(64) NOT NULL COMMENT '规范化结果摘要',
  `status` VARCHAR(24) NOT NULL COMMENT '接收、发布、已替代或失败',
  `fetched_at` DATETIME(6) NOT NULL COMMENT '获取时间',
  `published_slot` BIGINT UNSIGNED GENERATED ALWAYS AS (CASE WHEN status='published' THEN 1 END) STORED COMMENT '同一企业同月仅允许一个发布版本',
  `quality` JSON NULL COMMENT '取数告警和待分摊汇总',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`corp_id`, `expense_month`, `revision`),
  KEY `ix_2` (`corp_id`, `expense_month`, `status`),
  UNIQUE KEY `uk_3` (`id`, `revision`),
  UNIQUE KEY `uk_4` (`corp_id`, `expense_month`, `published_slot`),
  CONSTRAINT `ck_oa_expense_pull_1` CHECK (DAYOFMONTH(expense_month)=1 AND revision>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='OA月度取数版本';

-- 7. 店铺费用与月报
CREATE TABLE `oa_expense_row` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `pull_id` BIGINT UNSIGNED NOT NULL COMMENT '所属取数版本',
  `expense_type` VARCHAR(64) NOT NULL COMMENT 'OA费用类型',
  `scope_key` VARCHAR(160) NOT NULL COMMENT '部门或全体范围键',
  `department_name` VARCHAR(192) NULL COMMENT '来源部门',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '汇总原币金额',
  `currency` CHAR(3) NOT NULL COMMENT '原币',
  `approval_count` INT NOT NULL COMMENT '汇总审批件数',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`pull_id`, `expense_type`, `scope_key`),
  CONSTRAINT `ck_oa_expense_row_1` CHECK (approval_count>=0 AND CHAR_LENGTH(TRIM(scope_key))>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='OA月汇总行';

-- 7. 店铺费用与月报
CREATE TABLE `oa_store_mapping` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `corp_id` VARCHAR(128) NOT NULL COMMENT 'OA组织标识',
  `department_name` VARCHAR(192) NOT NULL COMMENT '部门名称',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '对应店铺',
  `valid_from` DATE NOT NULL COMMENT '生效月首日',
  `valid_to` DATE NULL COMMENT '截止月首日，不含',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`corp_id`, `department_name`, `valid_from`),
  UNIQUE KEY `uk_2` (`id`, `store_id`),
  KEY `ix_3` (`store_id`),
  CONSTRAINT `ck_oa_store_mapping_1` CHECK (DAYOFMONTH(valid_from)=1 AND (valid_to IS NULL OR (DAYOFMONTH(valid_to)=1 AND valid_to>valid_from)))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='部门店铺对应';

-- 7. 店铺费用与月报
CREATE TABLE `oa_expense_share` (
  `row_id` BIGINT UNSIGNED NOT NULL COMMENT '来源汇总行',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '分摊店铺',
  `mapping_id` BIGINT UNSIGNED NULL COMMENT '对应的部门映射',
  `basis` VARCHAR(32) NOT NULL COMMENT '分摊依据',
  `amount` DECIMAL(20,6) NOT NULL COMMENT '分摊原币金额',
  PRIMARY KEY (`row_id`, `store_id`),
  KEY `ix_1` (`store_id`),
  KEY `ix_2` (`mapping_id`, `store_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='OA店铺份额';

-- 7. 店铺费用与月报
CREATE TABLE `store_expense_input` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '费用店铺',
  `expense_month` DATE NOT NULL COMMENT '月份首日',
  `category` VARCHAR(64) NOT NULL COMMENT '经营费用科目',
  `currency` CHAR(3) NOT NULL COMMENT '原币',
  `amount` DECIMAL(20,6) NULL COMMENT '手工金额，清空时为空',
  `action` VARCHAR(16) NOT NULL COMMENT '补录、覆盖或清空',
  `observed_oa_revision` INT NULL COMMENT '操作时可见的取数版号',
  `observed_pull_id` BIGINT UNSIGNED NULL COMMENT '操作时可见的取数主键',
  `revision` INT NOT NULL COMMENT '科目内手工版本号',
  `request_key` VARCHAR(96) NOT NULL COMMENT '请求幂等键',
  `reason` VARCHAR(500) NOT NULL COMMENT '手工操作依据',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '操作人',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '记录时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`store_id`, `expense_month`, `category`, `currency`, `revision`),
  UNIQUE KEY `uk_2` (`request_key`),
  KEY `ix_3` (`observed_pull_id`, `observed_oa_revision`),
  KEY `ix_4` (`operator_id`),
  CONSTRAINT `ck_store_expense_input_1` CHECK (DAYOFMONTH(expense_month)=1 AND revision>0),
  CONSTRAINT `ck_store_expense_input_2` CHECK ((action='clear' AND amount IS NULL) OR (action IN ('manual','override') AND amount IS NOT NULL)),
  CONSTRAINT `ck_store_expense_input_3` CHECK ((observed_oa_revision IS NULL AND observed_pull_id IS NULL) OR (observed_oa_revision IS NOT NULL AND observed_pull_id IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='店铺费用手工版本';

-- 7. 店铺费用与月报
CREATE TABLE `report_period` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `entity_id` BIGINT UNSIGNED NOT NULL COMMENT '核算主体',
  `report_month` DATE NOT NULL COMMENT '报表月份首日',
  `current_version_no` INT NULL COMMENT '最新完整月报版本号',
  `data_revision` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '业务修订计数',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`entity_id`, `report_month`),
  KEY `ix_2` (`id`, `current_version_no`),
  CONSTRAINT `ck_report_period_1` CHECK (DAYOFMONTH(report_month)=1)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='报表期间';

-- 7. 店铺费用与月报
CREATE TABLE `store_fx_revision` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `store_id` BIGINT UNSIGNED NOT NULL COMMENT '核算店铺',
  `period_id` BIGINT UNSIGNED NOT NULL COMMENT '所属期间',
  `currency` CHAR(3) NOT NULL COMMENT '非人民币交易币种',
  `revision` INT NOT NULL COMMENT '店铺月币种内修订号',
  `mode` VARCHAR(8) NOT NULL COMMENT '手动或自动',
  `rate_to_cny` DECIMAL(18,8) NULL COMMENT '一单位原币折人民币金额',
  `quote_date` DATE NULL COMMENT '自动汇率报价日',
  `source` VARCHAR(64) NULL COMMENT '报价来源',
  `operator_id` BIGINT UNSIGNED NULL COMMENT '人工维护人',
  `note` VARCHAR(500) NULL COMMENT '备注',
  `recorded_at` DATETIME(6) NOT NULL COMMENT '记录时间',
  `request_key` VARCHAR(64) NOT NULL COMMENT '提交或任务幂等键',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`request_key`),
  UNIQUE KEY `uk_2` (`store_id`, `period_id`, `currency`, `revision`),
  KEY `ix_3` (`period_id`),
  KEY `ix_4` (`operator_id`),
  CONSTRAINT `ck_store_fx_revision_1` CHECK (currency<>'CNY' AND revision>0),
  CONSTRAINT `ck_store_fx_revision_2` CHECK ((mode='manual' AND rate_to_cny IS NOT NULL AND rate_to_cny>0 AND operator_id IS NOT NULL) OR (mode='auto' AND (rate_to_cny IS NULL OR (rate_to_cny>0 AND quote_date IS NOT NULL AND source IS NOT NULL))))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='店铺月汇率修订';

-- 7. 店铺费用与月报
CREATE TABLE `report_refresh` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `source_type` VARCHAR(48) NOT NULL COMMENT '触发来源类型',
  `source_id` VARCHAR(160) NOT NULL COMMENT '来源对象标识',
  `period_id` BIGINT UNSIGNED NOT NULL COMMENT '受影响的月份',
  `product_id` BIGINT UNSIGNED NULL COMMENT '商品范围，空表示不限定',
  `scope_key` VARCHAR(160) NOT NULL COMMENT '店铺或全局范围键',
  `state` VARCHAR(24) NOT NULL COMMENT '处理状态',
  `source_version` VARCHAR(128) NOT NULL COMMENT '触发来源版本',
  `job_key` VARCHAR(160) NOT NULL COMMENT '稳定任务幂等键',
  `next_retry_at` DATETIME(6) NULL COMMENT '重试时间',
  `attempts` INT NOT NULL DEFAULT 0 COMMENT '尝试次数',
  `lease_until` DATETIME(6) NULL COMMENT '任务锁到期',
  `lease_version` BIGINT UNSIGNED NOT NULL DEFAULT 0 COMMENT '工作进程领取版本',
  `error_code` VARCHAR(96) NULL COMMENT '最近错误码',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`job_key`),
  KEY `ix_2` (`state`, `next_retry_at`, `lease_until`),
  KEY `ix_3` (`period_id`, `state`),
  KEY `ix_4` (`product_id`),
  CONSTRAINT `ck_report_refresh_1` CHECK (attempts>=0 AND CHAR_LENGTH(TRIM(scope_key))>0 AND CHAR_LENGTH(TRIM(job_key))>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='报表重算任务';

-- 7. 店铺费用与月报
CREATE TABLE `report_revision` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `period_id` BIGINT UNSIGNED NOT NULL COMMENT '月报期间',
  `version_no` INT NOT NULL COMMENT '期间内发布序号',
  `job_key` VARCHAR(160) NOT NULL COMMENT '本次发布任务键',
  `data_revision` BIGINT UNSIGNED NOT NULL COMMENT '本次依据的数据版本',
  `reason_code` VARCHAR(96) NOT NULL COMMENT '重算原因',
  `source_ref` VARCHAR(192) NOT NULL COMMENT '摘要或来源任务组引用',
  `policy_version` VARCHAR(96) NOT NULL COMMENT '报表口径版本',
  `result_hash` CHAR(64) NOT NULL COMMENT '可比结果指纹',
  `quality_state` VARCHAR(32) NOT NULL COMMENT '完整性状态',
  `created_at` DATETIME(6) NOT NULL COMMENT '发布时间',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`period_id`, `version_no`),
  UNIQUE KEY `uk_2` (`period_id`, `job_key`),
  CONSTRAINT `ck_report_revision_1` CHECK (version_no>0 AND CHAR_LENGTH(TRIM(job_key))>0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='月报发布版本';

-- 7. 店铺费用与月报
CREATE TABLE `report_snapshot` (
  `id` BIGINT UNSIGNED NOT NULL AUTO_INCREMENT COMMENT '自增主键',
  `revision_id` BIGINT UNSIGNED NOT NULL COMMENT '所属发布版本',
  `scope_key` VARCHAR(160) NOT NULL COMMENT '主体或店铺范围键',
  `store_id` BIGINT UNSIGNED NULL COMMENT '店铺范围必填',
  `report_type` VARCHAR(48) NOT NULL COMMENT '报表类别',
  `part_no` INT NOT NULL COMMENT '快照分段编号',
  `payload` JSON NOT NULL COMMENT '版本化数据和核算依据',
  PRIMARY KEY (`id`),
  UNIQUE KEY `uk_1` (`revision_id`, `scope_key`, `report_type`, `part_no`),
  KEY `ix_2` (`store_id`, `revision_id`),
  CONSTRAINT `ck_report_snapshot_1` CHECK (part_no>0),
  CONSTRAINT `ck_report_snapshot_2` CHECK ((store_id IS NULL AND scope_key='company') OR (store_id IS NOT NULL AND scope_key=CONCAT('store/',store_id)))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='报表快照分段';

-- 7. 店铺费用与月报
CREATE TABLE `report_confirmation` (
  `revision_id` BIGINT UNSIGNED NOT NULL COMMENT '已确认的具体发布版本',
  `operator_id` BIGINT UNSIGNED NOT NULL COMMENT '确认人',
  `confirmed_at` DATETIME(6) NOT NULL COMMENT '确认时间',
  `request_key` VARCHAR(96) NOT NULL COMMENT '提交幂等键',
  PRIMARY KEY (`revision_id`),
  UNIQUE KEY `uk_1` (`request_key`),
  KEY `ix_2` (`operator_id`)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin COMMENT='月报确认记录';

-- 先建全部表，再建立外键，处理表头与生效版本的双向引用。保持默认限制删除。
ALTER TABLE `business_settings`
  ADD CONSTRAINT `fk_business_settings_1` FOREIGN KEY (`activated_by`) REFERENCES `app_user` (`id`);

ALTER TABLE `store`
  ADD CONSTRAINT `fk_store_1` FOREIGN KEY (`entity_id`) REFERENCES `business_settings` (`id`);

ALTER TABLE `store_currency_revision`
  ADD CONSTRAINT `fk_store_currency_revision_1` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`),
  ADD CONSTRAINT `fk_store_currency_revision_2` FOREIGN KEY (`recorded_by`) REFERENCES `app_user` (`id`);

ALTER TABLE `auth_identity`
  ADD CONSTRAINT `fk_auth_identity_1` FOREIGN KEY (`user_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `auth_session`
  ADD CONSTRAINT `fk_auth_session_1` FOREIGN KEY (`user_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `role_permission`
  ADD CONSTRAINT `fk_role_permission_1` FOREIGN KEY (`role_id`) REFERENCES `role` (`id`),
  ADD CONSTRAINT `fk_role_permission_2` FOREIGN KEY (`permission_id`) REFERENCES `permission` (`id`);

ALTER TABLE `user_role`
  ADD CONSTRAINT `fk_user_role_1` FOREIGN KEY (`user_id`) REFERENCES `app_user` (`id`),
  ADD CONSTRAINT `fk_user_role_2` FOREIGN KEY (`role_id`) REFERENCES `role` (`id`);

ALTER TABLE `user_role_store`
  ADD CONSTRAINT `fk_user_role_store_1` FOREIGN KEY (`user_role_id`) REFERENCES `user_role` (`id`),
  ADD CONSTRAINT `fk_user_role_store_2` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`);

ALTER TABLE `sync_checkpoint`
  ADD CONSTRAINT `fk_sync_checkpoint_1` FOREIGN KEY (`source_account_id`) REFERENCES `source_account` (`id`);

ALTER TABLE `sync_run`
  ADD CONSTRAINT `fk_sync_run_1` FOREIGN KEY (`checkpoint_id`) REFERENCES `sync_checkpoint` (`id`);

ALTER TABLE `sync_issue`
  ADD CONSTRAINT `fk_sync_issue_1` FOREIGN KEY (`run_id`) REFERENCES `sync_run` (`id`);

ALTER TABLE `catalog_item`
  ADD CONSTRAINT `fk_catalog_item_1` FOREIGN KEY (`source_account_id`) REFERENCES `source_account` (`id`);

ALTER TABLE `catalog_link`
  ADD CONSTRAINT `fk_catalog_link_1` FOREIGN KEY (`item_id`) REFERENCES `catalog_item` (`id`),
  ADD CONSTRAINT `fk_catalog_link_2` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`),
  ADD CONSTRAINT `fk_catalog_link_3` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `sku_rule`
  ADD CONSTRAINT `fk_sku_rule_1` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`);

ALTER TABLE `sku_component`
  ADD CONSTRAINT `fk_sku_component_1` FOREIGN KEY (`rule_id`) REFERENCES `sku_rule` (`id`),
  ADD CONSTRAINT `fk_sku_component_2` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`);

ALTER TABLE `product_rule`
  ADD CONSTRAINT `fk_product_rule_1` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`),
  ADD CONSTRAINT `fk_product_rule_2` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `provision_policy`
  ADD CONSTRAINT `fk_provision_policy_1` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `sales_order`
  ADD CONSTRAINT `fk_sales_order_1` FOREIGN KEY (`source_account_id`) REFERENCES `source_account` (`id`),
  ADD CONSTRAINT `fk_sales_order_2` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`),
  ADD CONSTRAINT `fk_sales_order_3` FOREIGN KEY (`id`, `applied_revision_no`) REFERENCES `sales_order_revision` (`order_id`, `revision_no`),
  ADD CONSTRAINT `fk_sales_order_4` FOREIGN KEY (`id`, `stock_revision_no`) REFERENCES `sales_order_revision` (`order_id`, `revision_no`);

ALTER TABLE `sales_order_revision`
  ADD CONSTRAINT `fk_sales_order_revision_5` FOREIGN KEY (`currency_revision_id`, `store_id`, `currency`) REFERENCES `store_currency_revision` (`id`, `store_id`, `currency`),
  ADD CONSTRAINT `fk_sales_order_revision_4` FOREIGN KEY (`reviewed_by`) REFERENCES `app_user` (`id`),
  ADD CONSTRAINT `fk_sales_order_revision_1` FOREIGN KEY (`order_id`) REFERENCES `sales_order` (`id`),
  ADD CONSTRAINT `fk_sales_order_revision_2` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`),
  ADD CONSTRAINT `fk_sales_order_revision_3` FOREIGN KEY (`order_id`, `base_revision_no`) REFERENCES `sales_order_revision` (`order_id`, `revision_no`);

ALTER TABLE `sales_order_line`
  ADD CONSTRAINT `fk_sales_order_line_1` FOREIGN KEY (`sku_rule_id`) REFERENCES `sku_rule` (`id`),
  ADD CONSTRAINT `fk_sales_order_line_2` FOREIGN KEY (`catalog_link_id`) REFERENCES `catalog_link` (`id`),
  ADD CONSTRAINT `fk_sales_order_line_3` FOREIGN KEY (`order_id`, `revision_no`) REFERENCES `sales_order_revision` (`order_id`, `revision_no`);

ALTER TABLE `sales_component`
  ADD CONSTRAINT `fk_sales_component_1` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`),
  ADD CONSTRAINT `fk_sales_component_2` FOREIGN KEY (`line_id`, `order_id`, `revision_no`) REFERENCES `sales_order_line` (`id`, `order_id`, `revision_no`);

ALTER TABLE `sales_fee`
  ADD CONSTRAINT `fk_sales_fee_1` FOREIGN KEY (`order_id`, `revision_no`) REFERENCES `sales_order_revision` (`order_id`, `revision_no`);

ALTER TABLE `sales_fee_allocation`
  ADD CONSTRAINT `fk_sales_fee_allocation_1` FOREIGN KEY (`fee_id`, `order_id`, `revision_no`) REFERENCES `sales_fee` (`id`, `order_id`, `revision_no`),
  ADD CONSTRAINT `fk_sales_fee_allocation_2` FOREIGN KEY (`component_id`, `order_id`, `revision_no`) REFERENCES `sales_component` (`id`, `order_id`, `revision_no`);

ALTER TABLE `sales_refund`
  ADD CONSTRAINT `fk_sales_refund_1` FOREIGN KEY (`order_id`) REFERENCES `sales_order` (`id`),
  ADD CONSTRAINT `fk_sales_refund_2` FOREIGN KEY (`id`, `applied_revision_no`) REFERENCES `sales_refund_revision` (`refund_id`, `revision_no`);

ALTER TABLE `sales_refund_revision`
  ADD CONSTRAINT `fk_sales_refund_revision_1` FOREIGN KEY (`refund_id`, `order_id`) REFERENCES `sales_refund` (`id`, `order_id`),
  ADD CONSTRAINT `fk_sales_refund_revision_2` FOREIGN KEY (`order_id`, `order_revision_no`, `currency`) REFERENCES `sales_order_revision` (`order_id`, `revision_no`, `currency`),
  ADD CONSTRAINT `fk_sales_refund_revision_3` FOREIGN KEY (`confirmed_by`) REFERENCES `app_user` (`id`);

ALTER TABLE `refund_allocation`
  ADD CONSTRAINT `fk_refund_allocation_1` FOREIGN KEY (`refund_id`, `revision_no`, `order_id`, `order_revision_no`) REFERENCES `sales_refund_revision` (`refund_id`, `revision_no`, `order_id`, `order_revision_no`),
  ADD CONSTRAINT `fk_refund_allocation_2` FOREIGN KEY (`component_id`, `order_id`, `order_revision_no`, `component_role`) REFERENCES `sales_component` (`id`, `order_id`, `revision_no`, `component_role`);

ALTER TABLE `inventory_batch`
  ADD CONSTRAINT `fk_inventory_batch_1` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`);

ALTER TABLE `stock_movement`
  ADD CONSTRAINT `fk_stock_movement_1` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`),
  ADD CONSTRAINT `fk_stock_movement_2` FOREIGN KEY (`reverses_id`, `product_id`) REFERENCES `stock_movement` (`id`, `product_id`);

ALTER TABLE `inbound_charge`
  ADD CONSTRAINT `fk_inbound_charge_1` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `inbound_charge_line`
  ADD CONSTRAINT `fk_inbound_charge_line_1` FOREIGN KEY (`charge_id`) REFERENCES `inbound_charge` (`id`),
  ADD CONSTRAINT `fk_inbound_charge_line_2` FOREIGN KEY (`batch_id`) REFERENCES `inventory_batch` (`id`);

ALTER TABLE `cost_revision`
  ADD CONSTRAINT `fk_cost_revision_1` FOREIGN KEY (`charge_id`) REFERENCES `inbound_charge` (`id`),
  ADD CONSTRAINT `fk_cost_revision_2` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`),
  ADD CONSTRAINT `fk_cost_revision_3` FOREIGN KEY (`reverses_id`) REFERENCES `cost_revision` (`id`);

ALTER TABLE `cost_revision_line`
  ADD CONSTRAINT `fk_cost_revision_line_1` FOREIGN KEY (`revision_id`) REFERENCES `cost_revision` (`id`),
  ADD CONSTRAINT `fk_cost_revision_line_2` FOREIGN KEY (`batch_id`) REFERENCES `inventory_batch` (`id`);

ALTER TABLE `fifo_revision`
  ADD CONSTRAINT `fk_fifo_revision_1` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`);

ALTER TABLE `stock_shortage`
  ADD CONSTRAINT `fk_stock_shortage_1` FOREIGN KEY (`estimated_by`) REFERENCES `app_user` (`id`),
  ADD CONSTRAINT `fk_stock_shortage_2` FOREIGN KEY (`component_id`, `product_id`) REFERENCES `sales_component` (`id`, `product_id`),
  ADD CONSTRAINT `fk_stock_shortage_3` FOREIGN KEY (`product_id`, `valid_from_rev`) REFERENCES `fifo_revision` (`product_id`, `rev_no`),
  ADD CONSTRAINT `fk_stock_shortage_4` FOREIGN KEY (`product_id`, `valid_to_rev`) REFERENCES `fifo_revision` (`product_id`, `rev_no`),
  ADD CONSTRAINT `fk_stock_shortage_5` FOREIGN KEY (`estimate_batch_id`, `product_id`) REFERENCES `inventory_batch` (`id`, `product_id`);

ALTER TABLE `sale_cost_detail`
  ADD CONSTRAINT `fk_sale_cost_detail_1` FOREIGN KEY (`component_id`, `product_id`) REFERENCES `sales_component` (`id`, `product_id`),
  ADD CONSTRAINT `fk_sale_cost_detail_2` FOREIGN KEY (`batch_id`, `product_id`) REFERENCES `inventory_batch` (`id`, `product_id`),
  ADD CONSTRAINT `fk_sale_cost_detail_3` FOREIGN KEY (`shortage_id`, `component_id`, `product_id`) REFERENCES `stock_shortage` (`id`, `component_id`, `product_id`),
  ADD CONSTRAINT `fk_sale_cost_detail_4` FOREIGN KEY (`product_id`, `valid_from_rev`) REFERENCES `fifo_revision` (`product_id`, `rev_no`),
  ADD CONSTRAINT `fk_sale_cost_detail_5` FOREIGN KEY (`product_id`, `valid_to_rev`) REFERENCES `fifo_revision` (`product_id`, `rev_no`);

ALTER TABLE `batch_allocation`
  ADD CONSTRAINT `fk_batch_allocation_1` FOREIGN KEY (`batch_id`) REFERENCES `inventory_batch` (`id`),
  ADD CONSTRAINT `fk_batch_allocation_2` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `batch_allocation_store`
  ADD CONSTRAINT `fk_batch_allocation_store_1` FOREIGN KEY (`allocation_id`) REFERENCES `batch_allocation` (`id`),
  ADD CONSTRAINT `fk_batch_allocation_store_2` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`);

ALTER TABLE `provision_movement`
  ADD CONSTRAINT `fk_provision_movement_6` FOREIGN KEY (`cancel_source_id`, `batch_id`, `product_id`) REFERENCES `cancel_source` (`id`, `batch_id`, `product_id`),
  ADD CONSTRAINT `fk_provision_movement_1` FOREIGN KEY (`policy_revision`) REFERENCES `provision_policy` (`id`),
  ADD CONSTRAINT `fk_provision_movement_2` FOREIGN KEY (`batch_id`, `product_id`) REFERENCES `inventory_batch` (`id`, `product_id`),
  ADD CONSTRAINT `fk_provision_movement_3` FOREIGN KEY (`rule_revision`, `product_id`) REFERENCES `product_rule` (`id`, `product_id`),
  ADD CONSTRAINT `fk_provision_movement_4` FOREIGN KEY (`product_id`, `calc_revision`) REFERENCES `fifo_revision` (`product_id`, `rev_no`),
  ADD CONSTRAINT `fk_provision_movement_5` FOREIGN KEY (`product_id`, `valid_to_rev`) REFERENCES `fifo_revision` (`product_id`, `rev_no`);

ALTER TABLE `provision_share`
  ADD CONSTRAINT `fk_provision_share_1` FOREIGN KEY (`movement_id`, `batch_id`) REFERENCES `provision_movement` (`id`, `batch_id`),
  ADD CONSTRAINT `fk_provision_share_2` FOREIGN KEY (`allocation_id`, `batch_id`) REFERENCES `batch_allocation` (`id`, `batch_id`),
  ADD CONSTRAINT `fk_provision_share_3` FOREIGN KEY (`allocation_id`, `store_id`) REFERENCES `batch_allocation_store` (`allocation_id`, `store_id`);

ALTER TABLE `issue_part`
  ADD CONSTRAINT `fk_issue_part_1` FOREIGN KEY (`cost_detail_id`, `component_id`, `product_id`, `batch_id`) REFERENCES `sale_cost_detail` (`id`, `component_id`, `product_id`, `batch_id`),
  ADD CONSTRAINT `fk_issue_part_2` FOREIGN KEY (`movement_id`, `batch_id`) REFERENCES `provision_movement` (`id`, `batch_id`);

ALTER TABLE `stock_count`
  ADD CONSTRAINT `fk_stock_count_1` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`),
  ADD CONSTRAINT `fk_stock_count_2` FOREIGN KEY (`actor_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `count_review`
  ADD CONSTRAINT `fk_count_review_1` FOREIGN KEY (`reviewed_by`) REFERENCES `app_user` (`id`),
  ADD CONSTRAINT `fk_count_review_2` FOREIGN KEY (`count_id`, `product_id`) REFERENCES `stock_count` (`id`, `product_id`),
  ADD CONSTRAINT `fk_count_review_3` FOREIGN KEY (`component_id`, `product_id`) REFERENCES `sales_component` (`id`, `product_id`);

ALTER TABLE `count_review_evidence`
  ADD CONSTRAINT `fk_count_review_evidence_1` FOREIGN KEY (`review_id`, `product_id`) REFERENCES `count_review` (`id`, `product_id`),
  ADD CONSTRAINT `fk_count_review_evidence_2` FOREIGN KEY (`batch_id`, `product_id`) REFERENCES `inventory_batch` (`id`, `product_id`);

ALTER TABLE `warehouse_policy`
  ADD CONSTRAINT `fk_warehouse_policy_1` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `inventory_adjustment`
  ADD CONSTRAINT `fk_inventory_adjustment_6` FOREIGN KEY (`policy_id`, `kind`, `approval_mode`) REFERENCES `warehouse_policy` (`id`, `kind`, `approval_mode`),
  ADD CONSTRAINT `fk_inventory_adjustment_7` FOREIGN KEY (`confirmed_by`) REFERENCES `app_user` (`id`),
  ADD CONSTRAINT `fk_inventory_adjustment_1` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`),
  ADD CONSTRAINT `fk_inventory_adjustment_2` FOREIGN KEY (`actor_id`) REFERENCES `app_user` (`id`),
  ADD CONSTRAINT `fk_inventory_adjustment_3` FOREIGN KEY (`stock_count_id`, `product_id`) REFERENCES `stock_count` (`id`, `product_id`),
  ADD CONSTRAINT `fk_inventory_adjustment_4` FOREIGN KEY (`review_id`, `product_id`) REFERENCES `count_review` (`id`, `product_id`),
  ADD CONSTRAINT `fk_inventory_adjustment_5` FOREIGN KEY (`original_adjustment_id`, `product_id`) REFERENCES `inventory_adjustment` (`id`, `product_id`);

ALTER TABLE `inventory_adjustment_line`
  ADD CONSTRAINT `fk_inventory_adjustment_line_1` FOREIGN KEY (`adjustment_id`, `product_id`) REFERENCES `inventory_adjustment` (`id`, `product_id`),
  ADD CONSTRAINT `fk_inventory_adjustment_line_2` FOREIGN KEY (`batch_id`, `product_id`) REFERENCES `inventory_batch` (`id`, `product_id`);

ALTER TABLE `cancel_source`
  ADD CONSTRAINT `fk_cancel_source_1` FOREIGN KEY (`adjustment_id`, `product_id`) REFERENCES `inventory_adjustment` (`id`, `product_id`),
  ADD CONSTRAINT `fk_cancel_source_2` FOREIGN KEY (`component_id`, `product_id`) REFERENCES `sales_component` (`id`, `product_id`),
  ADD CONSTRAINT `fk_cancel_source_3` FOREIGN KEY (`shortage_id`, `component_id`, `product_id`) REFERENCES `stock_shortage` (`id`, `component_id`, `product_id`),
  ADD CONSTRAINT `fk_cancel_source_4` FOREIGN KEY (`issue_part_id`, `component_id`, `product_id`, `batch_id`) REFERENCES `issue_part` (`id`, `component_id`, `product_id`, `batch_id`),
  ADD CONSTRAINT `fk_cancel_source_5` FOREIGN KEY (`adjustment_line_id`, `adjustment_id`, `product_id`, `batch_id`) REFERENCES `inventory_adjustment_line` (`id`, `adjustment_id`, `product_id`, `batch_id`),
  ADD CONSTRAINT `fk_cancel_source_6` FOREIGN KEY (`product_id`, `valid_from_rev`) REFERENCES `fifo_revision` (`product_id`, `rev_no`),
  ADD CONSTRAINT `fk_cancel_source_7` FOREIGN KEY (`product_id`, `valid_to_rev`) REFERENCES `fifo_revision` (`product_id`, `rev_no`);

ALTER TABLE `return_source`
  ADD CONSTRAINT `fk_return_source_5` FOREIGN KEY (`component_id`, `product_id`) REFERENCES `sales_component` (`id`, `product_id`),
  ADD CONSTRAINT `fk_return_source_6` FOREIGN KEY (`origin_batch_id`, `product_id`) REFERENCES `inventory_batch` (`id`, `product_id`),
  ADD CONSTRAINT `fk_return_source_1` FOREIGN KEY (`suggested_allocation_id`) REFERENCES `batch_allocation` (`id`),
  ADD CONSTRAINT `fk_return_source_2` FOREIGN KEY (`adjustment_line_id`, `product_id`, `batch_id`) REFERENCES `inventory_adjustment_line` (`id`, `product_id`, `batch_id`),
  ADD CONSTRAINT `fk_return_source_3` FOREIGN KEY (`issue_part_id`, `product_id`) REFERENCES `issue_part` (`id`, `product_id`),
  ADD CONSTRAINT `fk_return_source_4` FOREIGN KEY (`restore_movement_id`, `batch_id`) REFERENCES `provision_movement` (`id`, `batch_id`);

ALTER TABLE `return_provision_share`
  ADD CONSTRAINT `fk_return_provision_share_1` FOREIGN KEY (`return_source_id`) REFERENCES `return_source` (`id`),
  ADD CONSTRAINT `fk_return_provision_share_2` FOREIGN KEY (`source_share_id`) REFERENCES `provision_share` (`id`);

ALTER TABLE `oa_expense_row`
  ADD CONSTRAINT `fk_oa_expense_row_1` FOREIGN KEY (`pull_id`) REFERENCES `oa_expense_pull` (`id`);

ALTER TABLE `oa_store_mapping`
  ADD CONSTRAINT `fk_oa_store_mapping_1` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`);

ALTER TABLE `oa_expense_share`
  ADD CONSTRAINT `fk_oa_expense_share_1` FOREIGN KEY (`row_id`) REFERENCES `oa_expense_row` (`id`),
  ADD CONSTRAINT `fk_oa_expense_share_2` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`),
  ADD CONSTRAINT `fk_oa_expense_share_3` FOREIGN KEY (`mapping_id`, `store_id`) REFERENCES `oa_store_mapping` (`id`, `store_id`);

ALTER TABLE `store_expense_input`
  ADD CONSTRAINT `fk_store_expense_input_1` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`),
  ADD CONSTRAINT `fk_store_expense_input_2` FOREIGN KEY (`observed_pull_id`, `observed_oa_revision`) REFERENCES `oa_expense_pull` (`id`, `revision`),
  ADD CONSTRAINT `fk_store_expense_input_3` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `report_period`
  ADD CONSTRAINT `fk_report_period_1` FOREIGN KEY (`entity_id`) REFERENCES `business_settings` (`id`),
  ADD CONSTRAINT `fk_report_period_2` FOREIGN KEY (`id`, `current_version_no`) REFERENCES `report_revision` (`period_id`, `version_no`);

ALTER TABLE `store_fx_revision`
  ADD CONSTRAINT `fk_store_fx_revision_1` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`),
  ADD CONSTRAINT `fk_store_fx_revision_2` FOREIGN KEY (`period_id`) REFERENCES `report_period` (`id`),
  ADD CONSTRAINT `fk_store_fx_revision_3` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

ALTER TABLE `report_refresh`
  ADD CONSTRAINT `fk_report_refresh_1` FOREIGN KEY (`period_id`) REFERENCES `report_period` (`id`),
  ADD CONSTRAINT `fk_report_refresh_2` FOREIGN KEY (`product_id`) REFERENCES `product` (`id`);

ALTER TABLE `report_revision`
  ADD CONSTRAINT `fk_report_revision_1` FOREIGN KEY (`period_id`) REFERENCES `report_period` (`id`);

ALTER TABLE `report_snapshot`
  ADD CONSTRAINT `fk_report_snapshot_1` FOREIGN KEY (`revision_id`) REFERENCES `report_revision` (`id`),
  ADD CONSTRAINT `fk_report_snapshot_2` FOREIGN KEY (`store_id`) REFERENCES `store` (`id`);

ALTER TABLE `report_confirmation`
  ADD CONSTRAINT `fk_report_confirmation_1` FOREIGN KEY (`revision_id`) REFERENCES `report_revision` (`id`),
  ADD CONSTRAINT `fk_report_confirmation_2` FOREIGN KEY (`operator_id`) REFERENCES `app_user` (`id`);

-- 视图只读取已提交的当前明细。两个多行来源分别汇总，禁止先联接后求和。
CREATE VIEW `open_shortage` AS
SELECT s.id AS shortage_id, s.product_id, s.component_id, s.paid_at, s.initial_qty,
       COALESCE(m.matched_qty,0) AS matched_qty, COALESCE(c.cancelled_qty,0) AS cancelled_qty,
       s.initial_qty - COALESCE(m.matched_qty,0) - COALESCE(c.cancelled_qty,0) AS unmatched_qty
FROM stock_shortage s
LEFT JOIN (
    SELECT shortage_id,SUM(quantity) AS matched_qty
    FROM sale_cost_detail
    WHERE shortage_id IS NOT NULL AND valid_to_rev IS NULL
    GROUP BY shortage_id
) m ON m.shortage_id=s.id
LEFT JOIN (
    SELECT c.shortage_id,SUM(c.quantity) AS cancelled_qty
    FROM cancel_source c
    JOIN inventory_adjustment a ON a.id=c.adjustment_id
    LEFT JOIN inventory_adjustment r ON r.reversed_once=a.id
    WHERE c.shortage_id IS NOT NULL AND c.valid_to_rev IS NULL
      AND a.kind='unshipped_cancel' AND a.confirmed_at IS NOT NULL AND r.id IS NULL
    GROUP BY c.shortage_id
) c ON c.shortage_id=s.id
WHERE s.valid_to_rev IS NULL;

-- 差额非零必须核查。未补数为负同样报错，不以归零掩盖超分配。
CREATE VIEW `stock_balance` AS
SELECT p.id AS product_id,
       COALESCE(q.book_qty,0) AS book_qty, COALESCE(b.batch_remaining_qty,0) AS batch_remaining_qty,
       COALESCE(s.unmatched_qty,0) AS unmatched_qty,
       COALESCE(q.book_qty,0)-COALESCE(b.batch_remaining_qty,0)+COALESCE(s.unmatched_qty,0) AS difference_qty
FROM product p
LEFT JOIN (SELECT product_id,SUM(qty_delta) AS book_qty
           FROM stock_movement GROUP BY product_id) q ON q.product_id=p.id
LEFT JOIN (SELECT product_id,SUM(remaining_qty) AS batch_remaining_qty
           FROM inventory_batch WHERE voided_at IS NULL GROUP BY product_id) b ON b.product_id=p.id
LEFT JOIN (SELECT product_id,SUM(unmatched_qty) AS unmatched_qty
           FROM open_shortage GROUP BY product_id) s ON s.product_id=p.id;
