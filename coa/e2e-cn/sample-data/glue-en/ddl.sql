-- Athena DDL. Replace <DATA_BUCKET> and <PREFIX>.
CREATE DATABASE IF NOT EXISTS `<DATABASE>`;

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`customers` (
  `customer_id` string COMMENT 'Customer key, C001..',
  `customer_name` string COMMENT 'Name of the buying organisation',
  `city` string COMMENT 'City of the customer',
  `segment` string COMMENT 'Wholesale or Retail',
  `signup_date` date COMMENT 'Date the account was opened'
)
COMMENT 'Customers of Harbor Lane Outfitters (invented test data)'
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/customers/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`products` (
  `product_id` string,
  `product_name` string,
  `category` string,
  `unit_price` decimal(10,2)
)
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/products/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');

CREATE EXTERNAL TABLE IF NOT EXISTS `<DATABASE>`.`orders` (
  `order_id` int COMMENT 'Order key',
  `customer_id` string COMMENT 'References customers.customer_id',
  `product_id` string COMMENT 'References products.product_id',
  `order_date` date COMMENT 'Date the order was placed',
  `quantity` int COMMENT 'Units ordered',
  `amount` decimal(10,2) COMMENT 'Order value in USD = quantity x unit_price',
  `status` string COMMENT 'PAID, PENDING or CANCELLED'
)
COMMENT 'Sales orders, one product per order (invented test data)'
ROW FORMAT DELIMITED FIELDS TERMINATED BY ','
STORED AS TEXTFILE
LOCATION 's3://<DATA_BUCKET>/<PREFIX>/orders/'
TBLPROPERTIES ('skip.header.line.count'='1', 'classification'='csv');
