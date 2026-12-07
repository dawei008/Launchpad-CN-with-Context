-- Athena DDL. Replace <DATA_BUCKET> and <PREFIX>.
CREATE DATABASE IF NOT EXISTS `<DATABASE>`;

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`客户` (
  `客户编号` string COMMENT '客户主键，K001 起',
  `客户名称` string COMMENT '采购单位名称',
  `城市` string COMMENT '客户所在城市',
  `客户类型` string COMMENT '批发或零售',
  `注册日期` date COMMENT '开户日期'
)
COMMENT '青禾茶业的客户（虚构测试数据）'
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/customers/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`产品` (
  `产品编号` string,
  `产品名称` string,
  `品类` string,
  `单价` decimal(10,2)
)
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/products/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`订单` (
  `订单编号` int COMMENT '订单主键',
  `客户编号` string COMMENT '关联 客户.客户编号',
  `产品编号` string COMMENT '关联 产品.产品编号',
  `下单日期` date COMMENT '下单日期',
  `数量` int COMMENT '购买数量',
  `金额` decimal(10,2) COMMENT '订单金额（元）= 数量 × 单价',
  `状态` string COMMENT '已支付、待支付或已取消'
)
COMMENT '销售订单，每单一种产品（虚构测试数据）'
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/orders/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');
