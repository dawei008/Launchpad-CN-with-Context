-- Athena DDL. Replace <DATA_BUCKET> and <PREFIX>.
CREATE DATABASE IF NOT EXISTS `<DATABASE>`;

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`kehu` (
  `kehu_bianhao` string COMMENT '客户编号，主键，K001 起',
  `kehu_mingcheng` string COMMENT '客户名称（采购单位名称）',
  `chengshi` string COMMENT '客户所在城市',
  `kehu_leixing` string COMMENT '客户类型：批发或零售',
  `zhuce_riqi` date COMMENT '注册日期（开户日期）'
)
COMMENT '客户表：青禾茶业的客户（虚构测试数据）'
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/customers/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`chanpin` (
  `chanpin_bianhao` string,
  `chanpin_mingcheng` string,
  `pinlei` string,
  `danjia` decimal(10,2)
)
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/products/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`dingdan` (
  `dingdan_bianhao` int COMMENT '订单编号，主键',
  `kehu_bianhao` string COMMENT '客户编号，关联 kehu.kehu_bianhao',
  `chanpin_bianhao` string COMMENT '产品编号，关联 chanpin.chanpin_bianhao',
  `xiadan_riqi` date COMMENT '下单日期',
  `shuliang` int COMMENT '数量',
  `jine` decimal(10,2) COMMENT '金额（元）= 数量 × 单价',
  `zhuangtai` string COMMENT '状态：已支付、待支付或已取消'
)
COMMENT '订单表：销售订单，每单一种产品（虚构测试数据）'
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/orders/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');
