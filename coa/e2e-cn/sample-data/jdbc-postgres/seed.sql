-- Seed data for e2e_supply (invented test data). Run after schema.sql.
BEGIN;
SET search_path TO e2e_supply;
TRUNCATE shipments, warehouses, suppliers;
INSERT INTO suppliers (supplier_id, supplier_name, country, city, rating) VALUES
  (1, 'Cedar Peak Textiles', 'Canada', 'Calgary', 4),
  (2, 'Northlight Alloys', 'Norway', 'Bergen', 5),
  (3, '贺兰纺织厂', 'China', '银川', 4),
  (4, '西岭户外用品厂', 'China', '成都', 3),
  (5, 'Blue Heron Plastics', 'USA', 'Tacoma', 2);
INSERT INTO warehouses (warehouse_id, warehouse_name, city, capacity_units) VALUES
  (10, 'Portland Central', 'Portland', 5000),
  (11, 'Denver Foothills', 'Denver', 3200),
  (12, '银川西夏仓', '银川', 2400);
INSERT INTO shipments (shipment_id, supplier_id, warehouse_id, product_id, shipped_on, units, unit_cost, status, remark) VALUES
  (9001, 1, 10, 'P100', '2025-01-03', 200, '61.00', 'DELIVERED', 'on time'),
  (9002, 1, 11, 'P101', '2025-01-17', 150, '40.50', 'DELIVERED', 'on time'),
  (9003, 2, 10, 'P200', '2025-01-29', 60, '171.00', 'DELIVERED', 'two days late'),
  (9004, 3, 12, 'P201', '2025-02-06', 120, '52.00', 'DELIVERED', '按时到货'),
  (9005, 3, 10, 'P100', '2025-02-19', 180, '58.50', 'DELIVERED', '外箱轻微破损'),
  (9006, 4, 12, 'P301', '2025-03-02', 300, '22.00', 'DELIVERED', '按时到货'),
  (9007, 5, 11, 'P300', '2025-03-15', 500, '11.20', 'DELIVERED', 'on time'),
  (9008, 2, 11, 'P200', '2025-03-28', 40, '175.00', 'IN_TRANSIT', 'customs hold'),
  (9009, 4, 12, 'P301', '2025-04-09', 250, '21.50', 'DELIVERED', '延迟三天'),
  (9010, 5, 10, 'P300', '2025-04-22', 400, '11.00', 'DELAYED', 'carrier strike'),
  (9011, 1, 10, 'P100', '2025-05-06', 220, '60.00', 'DELIVERED', 'on time'),
  (9012, 3, 12, 'P201', '2025-05-20', 90, '53.00', 'IN_TRANSIT', '运输中');
COMMIT;
